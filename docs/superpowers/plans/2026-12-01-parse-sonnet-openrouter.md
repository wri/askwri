# Sonnet 5.5 parser: measure, ship, and re-parse the whole corpus once via Batch — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:**
1. Measure how much the Mistral-parsed production corpus lost. **Done:** `docs/research/2026-12-01-mistral-corpus-loss.md`.
2. Ship Claude Sonnet 5.5 as the parser. New and changed documents go through OpenRouter.
3. Re-parse all 619 existing production documents **once**, through the Anthropic Message Batches API on the user's key. Validate on a QA copy of production, then load into production.

**Architecture:**
- **Part 1** (done) is a read-only scorer of stored text against each PDF's text layer.
- **Part 2** adds a `worker/parsing/` package: one parse policy (prompt, budget, effort, routing pin, page split, blank rule, validation) used by two transports. The worker calls OpenRouter page by page; `scripts/batch_parse.py` calls the Batch API for the one-time rebuild. Mistral OCR and its Ghostscript shrink/split are removed.
- **The parse cache changes** from "re-parse whenever the parser changes" to "re-use text from these exact bytes until someone re-parses on purpose", with original stamps preserved. Rows the batch writes are therefore re-used on re-ingest: neither QA nor production calls a parser for them. A deliberate single-document re-parse is `reingest_all --ids … --reparse`.
- **Part 3** runs the batch, validates on QA, releases, and loads production.

**Tech Stack:** Python 3.12, `requests` (OpenRouter), `anthropic` SDK (Batch script only), `pypdf`, `pypdfium2` (eval only), psycopg 3, boto3, pytest.

---

## 0. Decisions, facts, scope

### Decisions (2026-12-01)

| Decision | Choice |
|---|---|
| Existing documents | **All 619 re-parsed once through the Anthropic Batch API on the user's key** (one-time cost, about $285–355). Part 1 found the loss widespread: only 159 of 619 documents keep 98% or more of their numbers. Re-parsing only the searchable documents through OpenRouter, then the documents in review on promotion, would cost about $570–700 in total. Batch for everything now is about half that and consistent at once. |
| Validation | **QA first:** clone production into QA, load the batch text, re-ingest, re-derive the cite floor, and run evals against a Mistral baseline taken just before. Evals only run against QA, the production release waits for the WRI key anyway, and rolling back production means a whole-database restore. Then load the same archive into production. |
| New and changed documents | Sonnet 5.5 through OpenRouter (WRI org key), pinned to Anthropic. |
| Re-parse trigger | **Only deliberate:** `reingest_all --ids … --reparse`, or `FORCE_REPARSE=true` on the worker. A routine re-ingest, a parser-model change or a policy-version bump never re-parses on its own, so a tagging or prompt campaign can't silently re-parse the corpus at about $600. |
| Mistral removal | Same PR. Existing Mistral rows remain as data, with their `mistral` stamps intact. |
| Key storage | `OPENROUTER_API_KEY` goes in the `INGESTION_WORKER_ENV` GitHub secret (qa repo-level, production env-scoped), per `docs/runbooks/secret-rotation.md`. The user does the secret write. Secrets Manager stays separate. |
| Prompt | The evaluated prompt verbatim plus format rules, passed through the Part 2 quality gate before shipping. |
| Routing | `provider: {only: ["anthropic"], allow_fallbacks: false, data_collection: "deny"}`. The consistency guarantee is unchanged: Anthropic's endpoint or nothing, and no host that trains on the data. **Zero data retention is not required** (user, 2026-12-01). Anthropic's own retention policy applies, and the corpus is published WRI material. |
| Keys until WRI's exists | There is no WRI OpenRouter key yet. **Local tests use the user's personal key, small runs only**: the quality gate is staged (8 → 27 → 100 pages, about $3 total) and needs the user's go-ahead per stage. The personal key is read from the login Keychain item the parser evaluation already uses (account `askwri-parser-eval`, service `openrouter-api-key`), and is **never** put in `.env*`, a GitHub secret or a deployed environment. The production release (Task 17) is blocked until the WRI key exists; QA validation (Task 16) runs before it with an interim `PARSE_BACKEND=pypdf` that never parses. |
| Page failure | Fails the document, naming the page. Nothing partial is stored. |
| Cost levers kept | Format rules (fewer output tokens); skip blank pages; retry a page rather than the document, and stop fast when an error cannot recover; a spend cap on the WRI OpenRouter key; the policy-version guard. |
| Transport parity | The Batch rows are produced by the Anthropic API directly; day-to-day parsing goes through OpenRouter. Both build requests from the same policy module, and the gate (Task 11) runs the 8 reference pages through both and requires equal scores before any batch spend. |
| Anthropic key | The user's own key, resolved by the SDK (`ANTHROPIC_API_KEY` exported in the user's terminal, or an `ant auth login` profile). Used only from the user's machine for the gate's Anthropic arm and the batch; never in a file, a secret or a deployed environment. |

### Measured facts relied on

- **Production (read-only, 2026-12-01):** 619 non-withdrawn documents, all `mistral` (614 `mistral-ocr-latest`, 5 `+gs300`), about 30,680 pages; 279 `searchable`, 340 `needs_review`.
- **Research 2026-11-26 §7:**
  - Mistral keeps 85.5% of numbers on ordinary pages and 77.1% over the 24 hard documents. Losses concentrate on chart pages, which come back as an `![img-N.jpeg]` placeholder, and on decimal-point drops.
  - Sonnet keeps 99.9% on ordinary pages and 99.8% on hard pages, with 96/96 reference cells via Claude Code but 80/96 via OpenRouter (one figure written as a flat list).
  - OpenRouter billed $18.52 per 1,000 ordinary pages and $23 per 1,000 dense pages.
- **Part 1 (2026-12-01, conservative figures):** 87.8% of numbers kept overall; searchable zh 76.7%; 2,323 chart pages lost at least half their numbers. Production has 30,687 pages.
- **Sonnet 5.5 API:**
  - Model `claude-sonnet-5-5`, $2/$10 per million tokens, half that through Batch.
  - Omitting `thinking` runs adaptive thinking; `disabled` thinking and a non-default `temperature` are both a 400. Effort defaults to `high`.
  - A request is capped at 32 MB. A batch is capped at 100,000 requests or 256 MB, and results are kept 29 days.
  - `fallbacks` is rejected on Batches.
- **Evaluated prompt** (`evaluation/results/parser-comparison-2026-11-24/recovery-v2/run-settings.json`, gitignored): verbatim in Task 4.

### Not in scope

Secrets Manager. Retrieval tuning beyond the cite-floor re-derivation every corpus change requires. The number-check guard. Self-hosting. Page-level resume across job retries.

---

## File map

| Path | Action | Responsibility |
|---|---|---|
| `evaluation/parser-eval/score_stored_corpus.py` | create | Part 1: read-only per-document loss report for an environment's stored text |
| `search-service/worker/parsing/{__init__,policy,pages,openrouter,document}.py` | create | the parse policy, page split and stitch, OpenRouter page client, document parser and startup check |
| `search-service/worker/stages/parse.py` | modify | dispatch `sonnet`; re-use rule; keep original stamps on a hit; delete Mistral, shrink, split |
| `search-service/worker/main.py` | modify | refuse to start on a misconfigured parser |
| `search-service/app/config.py` | modify | `parse_backend` Literal, Sonnet settings, Mistral settings removed |
| `search-service/scripts/reingest_all.py` | modify | `--reparse`: clear the cache stamp of the named documents before enqueuing |
| `search-service/scripts/batch_ocr.py`, `tests/test_batch_ocr_script.py` | delete | Mistral batch path |
| `search-service/scripts/parse_fixture.py`, `Dockerfile`, `tests/test_dockerfile_worker.py`, `.github/workflows/pr-check.yml`, `.env.example` | modify | drop Mistral and Ghostscript |
| `evaluation/parser-eval/run_adapter.py` | create | the production policy over an eval page set, through either transport (quality gate) |
| `search-service/scripts/batch_parse.py`, `tests/test_batch_parse_script.py` | create | one-time Batch rebuild: plan, submit, fetch, retry, assemble, load |
| `search-service/requirements.in` (+ compiled `.txt`) | modify | add `anthropic` |
| tests: `test_parse_policy.py`, `test_parse_pages.py`, `test_parse_openrouter.py` | create | |
| tests: `test_parse_backend.py`, `test_worker_stages.py`, `test_worker_pipeline.py`, `test_settings_secrets.py`, `test_model_pins.py`, `test_reingest_all_script.py` | modify | |
| `src/app/api/admin/intake/route.ts`, `src/app/admin/upload/page.tsx` | modify | comments and help text only |
| docs (Task 13) | modify | |

`PY` below means the main checkout's search-service venv: `/Users/davidgutelius/dev/askwrimvp/search-service/venv/bin/python`. Run pytest from `search-service/`.

---

## Part 1 — Measure the stored Mistral corpus (no API calls, no writes)

**Status: done** (2026-12-01). Commits `7d20251` (scorer) and `1fede49` (findings, `docs/research/2026-12-01-mistral-corpus-loss.md`). The tasks below are kept as the record of what ran.

### Task 1: Per-document scorer for stored text

**Files:** Create `evaluation/parser-eval/score_stored_corpus.py`; Modify `evaluation/parser-eval/README.md`

Why a new script rather than `score_qa_text.py`:
- (a) That script covers only the hard set.
- (b) It builds pages only from stored text, so a page the parser dropped entirely is never scored.
- (c) With one candidate, `score_text_layer.py`'s "suspect" rule (best candidate under 80%) flags exactly the pages this measurement exists to find.

This script includes every page and aggregates from the raw per-page rows. It excludes only pages whose text layer is damaged, and reports suspect pages separately rather than dropping them.

- [x] **Step 1: Create the script:**

```python
"""Per-document loss report for the text an environment already stores.

Read-only: SELECTs from the database and GETs PDFs from S3; no API calls, no
writes. For every non-withdrawn document with stored text it scores EVERY PDF
page (a page the parser dropped entirely scores as empty) against the page's
own text layer with score_text_layer.py, then aggregates per document.

Outputs in <out_dir>:
  documents.csv  one row per document: status, language, backend, pages,
                 scored pages, numbers kept (token-weighted), pages under 50%
                 and 90%, suspect pages, chart placeholders in the stored text
  summary.md     by status x language, the distribution, and the re-parse
                 set + page count + OpenRouter cost at several thresholds

Run (venv with psycopg[binary], boto3, pypdf, pypdfium2):
  ./scripts/with-remote-env.sh production <venv>/bin/python \
      evaluation/parser-eval/score_stored_corpus.py <pdf_dir> <out_dir> --bucket <bucket>

Caveats, printed in summary.md: the text layer can hold invisible text, which
inflates a page's reference (research §3); 'suspect' pages, where under 80% is
kept, are counted separately and must be checked by eye before a page is blamed
on the parser. Damaged layers (replacement/private-use characters) are excluded.
"""
import argparse
import collections
import csv
import json
import os
import pathlib
import re
import subprocess
import sys

import boto3
import psycopg
from pypdf import PdfReader, PdfWriter

HERE = pathlib.Path(__file__).resolve().parent
PLACEHOLDER = re.compile(r"!\[img-\d+\.\w+\]")
USD_PER_PAGE = {"ordinary": 18.52 / 1000, "dense": 23 / 1000}   # research §7.2 / §2
THRESHOLDS = (0.80, 0.90, 0.95, 0.98)

ap = argparse.ArgumentParser()
ap.add_argument("pdf_dir", type=pathlib.Path)
ap.add_argument("out_dir", type=pathlib.Path)
ap.add_argument("--bucket", required=True)
ap.add_argument("--limit", type=int, help="first N documents only (smoke run)")
a = ap.parse_args()
a.pdf_dir.mkdir(parents=True, exist_ok=True)
set_dir = a.out_dir / "set"
(set_dir / "source-pages").mkdir(parents=True, exist_ok=True)
stored = set_dir / "stored"
stored.mkdir(exist_ok=True)

with psycopg.connect(os.environ["DATABASE_URL"], sslmode="require", connect_timeout=20) as conn:
    conn.read_only = True
    docs = conn.execute(
        """SELECT d.external_id, d.s3_key, d.status, coalesce(d.language, '??'),
                  t.parse_backend, t.parse_model, t.full_text, t.page_boundaries
           FROM documents d JOIN document_texts t ON t.document_id = d.id
           WHERE d.status <> 'withdrawn' AND d.s3_key IS NOT NULL
           ORDER BY d.external_id""").fetchall()
if a.limit:
    docs = docs[:a.limit]

s3 = boto3.client("s3")
meta, manifest = {}, {"prompt": "unused (scoring only)", "documents": []}
for ext, key, status, lang, backend, model, full, bounds in docs:
    pdf_path = a.pdf_dir / f"{ext}.pdf"
    if not pdf_path.exists():
        try:
            pdf_path.write_bytes(s3.get_object(Bucket=a.bucket, Key=key)["Body"].read())
        except s3.exceptions.NoSuchKey:
            print(f"{ext}: PDF missing in S3, skipped", flush=True)
            continue
    reader = PdfReader(str(pdf_path))
    per_page, cursor = {}, 0
    for b in bounds or []:
        n, end = int(b["page"]), int(b["end_pos"])
        per_page[n], cursor = full[cursor:end].strip(), end
    pages = []
    for n in range(1, len(reader.pages) + 1):
        ident = f"{ext}--p{n}"
        w = PdfWriter()
        w.add_page(reader.pages[n - 1])
        with open(set_dir / "source-pages" / f"{ident}.pdf", "wb") as f:
            w.write(f)
        if per_page.get(n):
            (stored / f"{ident}.md").write_text(per_page[n])
        pages.append(n)
    manifest["documents"].append({"id": ext, "actual_language": lang if lang != "??" else "en",
                                  "declared_language": lang, "selected_pdf_pages": pages})
    meta[ext] = {"status": status, "language": lang, "backend": backend, "model": model,
                 "pages": len(pages), "placeholders": len(PLACEHOLDER.findall(full or ""))}
    print(f"{ext}: {len(pages)} pages", flush=True)

(set_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False))
subprocess.run([sys.executable, str(HERE / "score_text_layer.py"), str(set_dir), str(stored)],
               check=True, stdout=subprocess.DEVNULL)
rows = json.loads((set_dir / "text-layer-scores.json").read_text())

agg = collections.defaultdict(lambda: {"ref": 0, "kept": 0.0, "scored": 0, "lt50": 0,
                                       "lt90": 0, "suspect": 0, "empty": 0})
for r in rows:
    ext = r["page"].rsplit("--p", 1)[0]
    g = agg[ext]
    if r["damaged_ref"] is True or r["ref_numbers"] < 5 or r["num_recall"] is None:
        continue
    g["scored"] += 1
    g["ref"] += r["ref_numbers"]
    g["kept"] += r["num_recall"] * r["ref_numbers"]
    g["lt50"] += r["num_recall"] < 0.5
    g["lt90"] += r["num_recall"] < 0.9
    g["empty"] += bool(r["missing_output"])
    g["suspect"] += isinstance(r["damaged_ref"], str)

out_rows = []
for ext, m in meta.items():
    g = agg[ext]
    keep = g["kept"] / g["ref"] if g["ref"] else None
    out_rows.append({"external_id": ext, **m, "scored_pages": g["scored"], "ref_numbers": g["ref"],
                     "numbers_kept": None if keep is None else round(keep, 4),
                     "pages_lt50": g["lt50"], "pages_lt90": g["lt90"],
                     "pages_empty": g["empty"], "pages_suspect": g["suspect"]})
with open(a.out_dir / "documents.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(out_rows[0]))
    w.writeheader()
    w.writerows(out_rows)

def pct(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"

lines = ["# Stored-text loss report", "",
         f"{len(out_rows)} documents, {sum(r['pages'] for r in out_rows)} pages, "
         f"{sum(r['scored_pages'] for r in out_rows)} scored (>= 5 numbers, undamaged layer).", "",
         "Caveat: invisible text in a layer inflates the reference; 'suspect' pages "
         "(under 80% kept) must be checked by eye before blaming the parser.", "",
         "## By status and language (token-weighted numbers kept)", "",
         "| status | language | docs | pages | numbers kept | pages <50% | placeholders |",
         "|---|---|---|---|---|---|---|"]
groups = collections.defaultdict(list)
for r in out_rows:
    groups[(r["status"], r["language"])].append(r)
for (st, lg), rs in sorted(groups.items()):
    ref = sum(x["ref_numbers"] for x in rs)
    kept = sum((x["numbers_kept"] or 0) * x["ref_numbers"] for x in rs)
    lines.append(f"| {st} | {lg} | {len(rs)} | {sum(x['pages'] for x in rs)} | "
                 f"{pct(kept / ref if ref else None)} | {sum(x['pages_lt50'] for x in rs)} | "
                 f"{sum(x['placeholders'] for x in rs)} |")
lines += ["", "## Re-parse set by threshold (documents keeping fewer numbers than T)", "",
          "| T | status | docs | pages | OpenRouter $ (ordinary-dense) |", "|---|---|---|---|---|"]
for t in THRESHOLDS:
    for scope in ("searchable", "all"):
        rs = [r for r in out_rows if r["numbers_kept"] is not None and r["numbers_kept"] < t
              and (scope == "all" or r["status"] == "searchable")]
        p = sum(r["pages"] for r in rs)
        lines.append(f"| {t:.2f} | {scope} | {len(rs)} | {p} | "
                     f"${p * USD_PER_PAGE['ordinary']:,.0f}-{p * USD_PER_PAGE['dense']:,.0f} |")
all_pages = sum(r["pages"] for r in out_rows)
lines += ["", f"Full re-parse of all {all_pages} pages: "
          f"${all_pages * USD_PER_PAGE['ordinary']:,.0f}-{all_pages * USD_PER_PAGE['dense']:,.0f} (OpenRouter)."]
(a.out_dir / "summary.md").write_text("\n".join(lines) + "\n")
print((a.out_dir / "summary.md").read_text())
```

- [x] **Step 2: Smoke-run on 5 documents against qa**, which holds Mistral text for a subset. First set up the eval venv once: `python3 -m venv /tmp/parser-eval-venv && /tmp/parser-eval-venv/bin/pip install "psycopg[binary]" boto3 pypdf pypdfium2`. Read the qa worker's bucket name (non-secret) from its task definition:

```bash
aws ecs describe-task-definition --region us-east-2 --task-definition askwri-app-qa-ingestion-worker \
  --query "taskDefinition.containerDefinitions[0].environment[?name=='DOCUMENTS_S3_BUCKET'].value" --output text
./scripts/with-remote-env.sh qa /tmp/parser-eval-venv/bin/python evaluation/parser-eval/score_stored_corpus.py \
  ~/askwri-pdfs ~/askwri-loss-qa-smoke --bucket <bucket> --limit 5
```

  Expected: 5 documents listed, then a `summary.md` printed with non-empty tables. Check one document by hand: open `documents.csv`, pick a page under 50% in `set/text-layer-scores.json`, and compare the PDF page with `set/stored/<page>.md`. The loss should be visible, typically a chart or table.

- [x] **Step 3: Add the README row.** Under Workflow in `evaluation/parser-eval/README.md`, add step `0c | score_stored_corpus.py <pdf_dir> <out_dir> --bucket B [--limit N] | Per-document loss report for any environment's stored text: every page, including ones the parser dropped; suspect pages counted, not hidden. Read-only; run through scripts/with-remote-env.sh <env>`.

- [x] **Step 4: Commit.** `git add evaluation/parser-eval && git commit -m "eval(parser): per-document loss report for stored corpus text"`

### Task 2: Run it on production and write it up

- [x] **Step 1: Run against production** (read-only; the user has authorised read-only production access for this measurement). Use the production worker's bucket, read the same way with `askwri-app-production-ingestion-worker`.

```bash
./scripts/with-remote-env.sh production /tmp/parser-eval-venv/bin/python evaluation/parser-eval/score_stored_corpus.py \
  ~/askwri-pdfs ~/askwri-loss-production-2026-12 --bucket <bucket>
```

  Expected: about 619 documents and about 30,700 pages. It takes tens of minutes, mostly S3 download and page rendering.

- [x] **Step 2: Check the suspect and worst pages by eye.** Take the 10 worst documents and every document with suspect pages. For 2 pages each, compare the rendered page, the text layer and the stored text. Record whether the loss is real (chart placeholder, dropped decimal, missing table) or hidden text in the layer.

- [x] **Step 3: Write up the findings.** Write `docs/research/2026-12-0X-mistral-corpus-loss.md`:
  - headline numbers by status and language;
  - the threshold table (documents, pages, cost);
  - what the by-eye checks found;
  - the options, with the measured numbers filled in:
    - **C:** targeted re-parse of documents under a threshold, searchable documents first;
    - **A′:** full re-parse through the worker;
    - **B:** leave everything as is.
  - Note that `needs_review` documents can be re-parsed when promoted instead of now.
  - The decision belongs to the user. Commit the doc; keep `documents.csv` out of the repo (it lists document ids).

---

## Part 2 — Code: Sonnet parser, re-use rule, Batch rebuild script (one PR to `qa`)

### Task 3: Settings

**Files:** Modify `search-service/app/config.py:216-231`; Create `search-service/worker/parsing/__init__.py`; Test `search-service/tests/test_parse_backend.py`

- [ ] **Step 1: Write the failing tests.** Replace the whole of `tests/test_parse_backend.py` with:

```python
"""parse_backend is validated at startup and dispatches to the right parser.

Contract: _parse_pdf(content) -> (full_text, page_boundaries), boundaries
[{"page": N, "end_pos": P}] with the ORIGINAL document's page numbers.
"""
import pytest
from pydantic import ValidationError

from app.config import Settings, get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_parse_backend_defaults_to_pypdf(monkeypatch):
    monkeypatch.delenv("PARSE_BACKEND", raising=False)
    assert get_settings().parse_backend == "pypdf"


def test_unknown_backend_is_rejected_at_startup():
    # A retired or misspelled backend must stop the worker, not fall through
    # to pypdf (the pre-2026-12 behaviour the migration runbook warned about).
    with pytest.raises(ValidationError):
        Settings(parse_backend="mistral")


def test_sonnet_branch_dispatches_to_the_policy_parser(monkeypatch):
    from worker.stages import parse
    monkeypatch.setenv("PARSE_BACKEND", "sonnet")
    monkeypatch.setattr("worker.parsing.document.parse_document",
                        lambda content: ("page one", [{"page": 1, "end_pos": 8}]))
    assert parse._parse_pdf(b"%PDF-") == ("page one", [{"page": 1, "end_pos": 8}])


def test_pypdf_branch_untouched_by_default(monkeypatch):
    from worker.stages import parse
    monkeypatch.delenv("PARSE_BACKEND", raising=False)
    called = {}
    monkeypatch.setattr(parse, "_parse_pdf_pypdf", lambda c: called.setdefault("pypdf", ("t", [])))
    parse._parse_pdf(b"%PDF-")
    assert "pypdf" in called


def test_stamp_names_model_and_policy_version(monkeypatch):
    from worker.parsing.policy import POLICY_VERSION
    from worker.stages import parse
    monkeypatch.setenv("PARSE_BACKEND", "sonnet")
    assert parse._parse_model(get_settings()) == f"claude-sonnet-5-5+{POLICY_VERSION}"
    monkeypatch.setenv("PARSE_BACKEND", "pypdf")
    get_settings.cache_clear()
    assert parse._parse_model(get_settings()) == ""
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_backend.py -v`. Expected: FAIL; `Settings(parse_backend="mistral")` raises nothing.

- [ ] **Step 3: Replace the settings block.** In `app/config.py`, replace lines 216–231 (from `# PDF parse backend` through `force_reparse: bool = False`) with:

```python
    # PDF parse backend. "pypdf" = the PDF's text layer (code default: needs
    # no key; stays the validation oracle). "sonnet" = Claude Sonnet 5.5
    # transcribing one page per request under worker/parsing/policy.py.
    # Selected per environment through the worker's env. Any other value fails
    # at startup: before 2026-12 an unknown value silently fell through to
    # pypdf. Existing rows stamped 'mistral' stay valid as data (see
    # worker/stages/parse.py REUSABLE_BACKENDS).
    parse_backend: Literal["pypdf", "sonnet"] = "pypdf"
    # The parser model's canonical (Anthropic API) id, stamped on new rows as
    # "<parse_model>+<POLICY_VERSION>". Changing it does NOT re-parse stored
    # text: re-parsing is deliberate (reingest_all --reparse, FORCE_REPARSE).
    parse_model: str = "claude-sonnet-5-5"
    # The same model's OpenRouter route. tests/test_model_pins.py asserts it
    # names parse_model; the worker refuses a response served by anything else.
    parse_openrouter_model: str = "anthropic/claude-sonnet-5.5"
    # SecretStr (see OPENAI_API_KEY above). Unwrap only in
    # worker/parsing/openrouter.py:_auth_header.
    openrouter_api_key: SecretStr = SecretStr("")
    # Pages in flight per document. Measured 7.2 s/page (research §7.2), so 8
    # keeps a 300-page document near 5 minutes, inside WORKER_REAP_MINUTES (15).
    parse_concurrency: int = 8
    parse_page_timeout_s: float = 300.0
    # Attempts per page before the document fails (retryable HTTP, truncation,
    # empty output on a page with text). A non-retryable error stops at once.
    parse_page_attempts: int = 3
    # Worker-wide escape hatch: bypass the parse cache for every job. For one
    # document, use `reingest_all --ids <id> --reparse` instead.
    force_reparse: bool = False
```

- [ ] **Step 4: Create the package marker.** Create `worker/parsing/__init__.py` containing `"""Sonnet page parser: one policy (policy.py), two transports (openrouter.py for the worker, scripts/batch_parse.py for the one-time rebuild)."""`

- [ ] **Step 5: Commit.** The remaining tests in this file pass at Task 7. `git add search-service/app/config.py search-service/worker/parsing/__init__.py search-service/tests/test_parse_backend.py && git commit -m "feat(parse): validate PARSE_BACKEND; Sonnet parser settings"`

### Task 4: The parse policy

**Files:** Create `search-service/worker/parsing/policy.py`; Test `search-service/tests/test_parse_policy.py`. **Do Task 5 Step 3 first** (`policy` imports `pages`).

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_policy.py`:

```python
"""The parse policy is the single source of what a page becomes.

POLICY_VERSION is stamped on every row the parser writes, so it must change
whenever emitted text can change. Otherwise two different policies share one
stamp and the corpus's provenance lies.
"""
from worker.parsing import policy

# One entry per released policy version. When this fails because you changed
# the policy: bump POLICY_VERSION and add the new fingerprint here. A bump does
# not re-parse stored text; re-parsing is deliberate (reingest_all --reparse).
PINNED = {
    "p1": "REPLACE_WITH_STEP_4_OUTPUT",
}

PDF = b"%PDF-1.4 tiny"


def test_policy_fingerprint_is_pinned_for_this_version():
    assert policy.fingerprint() == PINNED[policy.POLICY_VERSION], (
        "The parse policy changed without a POLICY_VERSION bump."
    )


def test_body_carries_prompt_budget_effort_and_no_sampling_or_thinking():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    text = [p for p in o["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    assert text == policy.PROMPT
    assert o["max_tokens"] == policy.MAX_TOKENS
    assert o["reasoning"] == {"effort": policy.EFFORT}
    # temperature is a 400 on Sonnet 5.5; omitting thinking = adaptive (evaluated config)
    assert "temperature" not in o and "thinking" not in o


def test_both_transports_send_the_same_prompt_budget_and_effort():
    """The batch rebuild (Anthropic API) and the worker (OpenRouter) must ask
    for the same thing, or batch-written rows would not match what the worker
    produces for new documents."""
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    a = policy.anthropic_params("claude-sonnet-5-5", PDF)
    a_text = [p for p in a["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    assert a_text == policy.PROMPT
    assert a["max_tokens"] == o["max_tokens"] == policy.MAX_TOKENS
    assert a["output_config"] == {"effort": policy.EFFORT}
    assert "temperature" not in a and "thinking" not in a and "fallbacks" not in a
    assert [p["type"] for p in a["messages"][0]["content"]] == ["document", "text"]


def test_pinned_to_anthropic_with_native_pdf_and_document_first():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    assert o["provider"] == {"only": ["anthropic"], "allow_fallbacks": False,
                             "data_collection": "deny"}
    assert o["plugins"] == [{"id": "file-parser", "pdf": {"engine": "native"}}]
    assert [p["type"] for p in o["messages"][0]["content"]] == ["file", "text"]


def test_normalize_strips_only_a_wrapping_fence():
    assert policy.normalize("```markdown\n# T\n\nbody\n```") == "# T\n\nbody"
    inner = "# T\n\n```\ncode on the page\n```\n\nafter"
    assert policy.normalize(inner) == inner
    assert policy.normalize("  text \n") == "text"


def test_page_problem():
    assert policy.page_problem("ok", "stop", 5000) is None
    assert policy.page_problem("", "stop", 0) is None
    assert "did not finish" in policy.page_problem("half", "length", 900)
    assert "refusal" in policy.page_problem("", "refusal", 900)
    assert "empty output" in policy.page_problem("", "stop", 900)


def test_html_table_detection():
    assert policy.has_html_table("<TABLE><tr><td>1</td></tr></TABLE>")
    assert not policy.has_html_table("| a | b |\n|---|---|\n| 1 | 2 |")
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_policy.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `worker/parsing/policy.py`:**

```python
"""The parse policy: what a PDF page is turned into, and how that is asked for.

Two transports build their requests here: the worker through OpenRouter
(openrouter_body) and the one-time rebuild through the Anthropic Batch API
(anthropic_params). Same model, prompt, budget and effort either way, so a page
becomes the same kind of text whichever path parsed it.

POLICY_VERSION is stamped on every row the Sonnet parser writes
("<parse_model>+<POLICY_VERSION>"). Bump it whenever anything that changes
emitted text changes: the prompt, MAX_TOKENS, EFFORT, the routing pin, the page
split or blank rule (pages.py), or normalize(). tests/test_parse_policy.py
pins a fingerprint of the constants per version, so an unbumped change to them
fails CI; logic changes in normalize()/pages.py are not fingerprinted, so bump
by hand. A bump does NOT re-parse stored text; that is always deliberate
(reingest_all --reparse). The version tells you which policy produced a row.
"""
import base64
import hashlib
import json
import re

from worker.parsing import pages

POLICY_VERSION = "p1"

# The 24 November 2026 evaluation's prompt, verbatim
# (evaluation/results/parser-comparison-2026-11-24/recovery-v2/run-settings.json).
BASE_PROMPT = (
    "Transcribe this single PDF page exhaustively and verbatim in its original "
    "language into Markdown. Preserve logical reading order, all headings, "
    "paragraphs, numbers, units, captions, footnotes, references, headers and "
    "footers. Represent tables with their row and column relationships. Do not "
    "summarize, translate, paraphrase, infer, or omit content. Include visible "
    "chart labels and values; do not invent values from geometry. Do not "
    "generate figure descriptions. Return only the transcription, without a "
    "code fence."
)

# Added for production; measured by the Task 11 gate. Pipe tables keep one table
# format corpus-wide and cost fewer output tokens than HTML. The grouping rule
# targets Sonnet's one evaluated defect: a four-column Portuguese figure
# returned as a flat list (80/96 reference cells).
FORMAT_RULES = (
    "Format rules:\n"
    "- Write every table as a Markdown pipe table with a header row. Never use "
    "HTML. When a cell spans several rows or columns, repeat its text in each "
    "cell it covers.\n"
    "- When a figure or list arranges items in labelled columns or groups, "
    "transcribe it as a table with those columns, not as a single list.\n"
    "- Write nothing before or after the transcription.\n"
    "- If the page has no visible text, return nothing."
)

PROMPT = f"{BASE_PROMPT}\n\n{FORMAT_RULES}"

MAX_TOKENS = 24000   # the evaluation's output budget
EFFORT = "high"      # Sonnet 5.5's default, stated explicitly

# Served by Anthropic's first-party endpoint or not at all: no other host, no
# fallback, no provider that collects data. Zero data retention is deliberately
# not required (decision 2026-12-01); adding "zdr": True is a policy bump.
PROVIDER = {"only": ["anthropic"], "allow_fallbacks": False,
            "data_collection": "deny"}

# A page whose text layer holds at least this many characters must not come
# back empty. Only EMPTY fails: a ratio rule would trip on invisible text layers
# (research §3: one page hides a 15,700-character spreadsheet).
EMPTY_OUTPUT_MIN_LAYER_CHARS = 200

# Requests are capped at 32 MB, and base64 inflates the bytes 1.37x.
MAX_PAGE_PDF_BYTES = 22 * 1024 * 1024

_FENCE = re.compile(r"\A```[A-Za-z]*\n(.*)\n```\Z", re.S)
_HTML_TABLE = re.compile(r"<table\b", re.I)


def normalize(text: str | None) -> str:
    """Strip outer whitespace and one code fence wrapping the WHOLE reply."""
    text = (text or "").strip()
    m = _FENCE.match(text)
    return m.group(1).strip() if m else text


def has_html_table(text: str) -> bool:
    return bool(_HTML_TABLE.search(text))


def page_problem(text: str, finish: str, layer_chars: int) -> str | None:
    """Why this page's (normalized) output cannot be stored, or None.
    `finish` is mapped so 'stop' means completed; 'length' is truncation,
    'refusal' a safety decline."""
    if finish != "stop":
        return f"did not finish (finish={finish})"
    if not text and layer_chars >= EMPTY_OUTPUT_MIN_LAYER_CHARS:
        return f"empty output for a page whose text layer has {layer_chars} characters"
    return None


def openrouter_body(route: str, pdf: bytes) -> dict:
    """Chat Completions body for one page."""
    return {
        "model": route,
        "max_tokens": MAX_TOKENS,
        "reasoning": {"effort": EFFORT},
        "provider": PROVIDER,
        "plugins": [{"id": "file-parser", "pdf": {"engine": "native"}}],
        "usage": {"include": True},
        "messages": [{"role": "user", "content": [
            {"type": "file", "file": {
                "filename": "page.pdf",
                "file_data": "data:application/pdf;base64," + base64.b64encode(pdf).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def anthropic_params(model: str, pdf: bytes) -> dict:
    """Messages API params for one page: the one-time Batch rebuild
    (scripts/batch_parse.py). Same prompt, budget and effort as openrouter_body;
    thinking omitted (adaptive, as evaluated); no fallbacks (another model's
    text would break consistency, and Batches reject them anyway)."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                            "data": base64.b64encode(pdf).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def fingerprint() -> str:
    """Hash of every policy constant that changes emitted text."""
    material = {
        "prompt": PROMPT, "max_tokens": MAX_TOKENS, "effort": EFFORT,
        "provider": PROVIDER, "empty_min": EMPTY_OUTPUT_MIN_LAYER_CHARS,
        "blank_max_stream_bytes": pages.BLANK_MAX_STREAM_BYTES,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
```

- [ ] **Step 4: Pin the fingerprint.** Run: `PY -c "from worker.parsing.policy import fingerprint; print(fingerprint())"` and paste the output in place of `REPLACE_WITH_STEP_4_OUTPUT`.

- [ ] **Step 5: Run the tests.** Run: `PY -m pytest tests/test_parse_policy.py -v`. Expected: PASS.

- [ ] **Step 6: Commit.** `git add search-service/worker/parsing/policy.py search-service/tests/test_parse_policy.py && git commit -m "feat(parse): the Sonnet parse policy"`

### Task 5: Page split, blank rule, stitch

**Files:** Create `search-service/worker/parsing/pages.py`; Test `search-service/tests/test_parse_pages.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_pages.py`:

```python
import io

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from worker.parsing import pages


def _pdf(*kinds: str) -> bytes:
    """One page per kind: 'text' (Helvetica text), 'blank', 'drawing' (vector
    shapes, no text: a chart with no labels must NOT count as blank)."""
    w = PdfWriter()
    for kind in kinds:
        page = w.add_blank_page(300, 300)
        if kind == "blank":
            continue
        stream = DecodedStreamObject()
        if kind == "text":
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): w.add_object(font)})})
            stream.set_data(b"BT /F1 12 Tf 20 150 Td (Emissions fell 4.5 percent) Tj ET")
        else:
            stream.set_data(b"0 0 1 rg " + b" ".join(
                f"{x} {x} 40 40 re f".encode() for x in range(10, 250, 20)))
        page[NameObject("/Contents")] = w.add_object(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_split_keeps_every_page_with_its_original_number():
    got = pages.split_pages(_pdf("text", "blank", "drawing", "text"))
    assert [p.number for p in got] == [1, 2, 3, 4]
    for p in got:
        assert len(PdfReader(io.BytesIO(p.pdf)).pages) == 1


def test_blank_only_when_no_text_no_images_and_no_drawing():
    got = pages.split_pages(_pdf("text", "blank", "drawing"))
    assert [p.blank for p in got] == [False, True, False]
    assert got[0].layer_chars > 0 and got[1].layer_chars == 0


def test_stitch_matches_the_page_boundary_contract():
    full, bounds = pages.stitch({3: "three", 1: "one", 2: "  "})
    assert full == "one\n\nthree"
    # Empty pages are skipped but never renumber later pages (the R4 fix).
    assert bounds == [{"page": 1, "end_pos": 3}, {"page": 3, "end_pos": 10}]
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_pages.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `worker/parsing/pages.py`:**

```python
"""Split a PDF into the single-page PDFs the parse policy sends, and stitch the
page texts back into the stage's (full_text, page_boundaries) contract.

The split is the parser evaluation's own (pypdf PdfWriter, one page at a time:
evaluation/parser-eval/build_set.py), so production sends what was measured.
Page numbers are the ORIGINAL document's, so citations point at the right page.
"""
import io
from dataclasses import dataclass

from pypdf import PdfReader, PdfWriter

# Blank = no text layer, no image/form XObjects, and a content stream at most
# this long: nothing a model could transcribe. Vector charts and photo pages
# are NOT blank and are always sent.
BLANK_MAX_STREAM_BYTES = 64


@dataclass(frozen=True)
class SourcePage:
    number: int        # 1-based page number in the original document
    pdf: bytes         # that page alone, as a PDF
    layer_chars: int   # characters in the page's own text layer
    blank: bool        # nothing to transcribe; not sent to the model


def _layer_chars(page) -> int:
    try:
        return len((page.extract_text() or "").strip())
    except Exception:  # noqa: BLE001: a damaged text layer is still a page to send
        return 0


def _is_blank(page, layer_chars: int) -> bool:
    if layer_chars:
        return False
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else {}
    if resources.get("/XObject"):
        return False
    contents = page.get_contents()
    data = contents.get_data() if contents is not None else b""
    return len(data.strip()) <= BLANK_MAX_STREAM_BYTES


def split_pages(content: bytes) -> list[SourcePage]:
    reader = PdfReader(io.BytesIO(content))
    out = []
    for number, page in enumerate(reader.pages, start=1):
        chars = _layer_chars(page)
        writer = PdfWriter()
        writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        out.append(SourcePage(number, buf.getvalue(), chars, _is_blank(page, chars)))
    return out


def stitch(texts: dict[int, str]) -> tuple[str, list]:
    """{page number: text} -> (full_text, boundaries). Same join as every
    backend before it: blank-line separated, empty pages skipped without
    renumbering the rest."""
    page_texts, boundaries, pos = [], [], 0
    for number in sorted(texts):
        text = (texts[number] or "").strip()
        if text:
            page_texts.append(text)
            pos += len(text) + 2
            boundaries.append({"page": number, "end_pos": pos - 2})
    return "\n\n".join(page_texts), boundaries
```

- [ ] **Step 4: Run the tests.** Run: `PY -m pytest tests/test_parse_pages.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git add search-service/worker/parsing/pages.py search-service/tests/test_parse_pages.py && git commit -m "feat(parse): single-page split, blank-page rule, stitch"`

### Task 6: OpenRouter page client and document parser

**Files:** Create `search-service/worker/parsing/openrouter.py`, `search-service/worker/parsing/document.py`; Modify `search-service/worker/main.py:116`; Test `search-service/tests/test_parse_openrouter.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_openrouter.py`:

```python
import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, openrouter, policy
from worker.parsing.pages import SourcePage

ROUTE = "anthropic/claude-sonnet-5.5"


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = str(body)

    def json(self):
        return self._body


def ok(text, finish="end_turn", model=ROUTE, provider="Anthropic", cost=0.02):
    return Resp(200, {"model": model, "provider": provider, "usage": {"cost": cost},
                      "choices": [{"finish_reason": "stop", "native_finish_reason": finish,
                                   "message": {"content": text}}]})


class FakeAPI:
    def __init__(self, *responses):
        self.responses, self.bodies, self.headers = list(responses), [], []

    def post(self, url, headers=None, json=None, timeout=None):
        assert url == openrouter.API
        self.bodies.append(json)
        self.headers.append(headers)
        return self.responses.pop(0)


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                    parse_page_attempts=3)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(openrouter.time, "sleep", lambda s: None)


PAGE = SourcePage(number=4, pdf=b"%PDF-page", layer_chars=900, blank=False)


def install(monkeypatch, *responses):
    api = FakeAPI(*responses)
    monkeypatch.setattr(openrouter.requests, "post", api.post)
    return api


def test_sends_the_policy_body_with_the_real_key(monkeypatch, settings):
    api = install(monkeypatch, ok("# Title"))
    assert openrouter.parse_page(settings, PAGE) == ("# Title", 0.02)
    assert api.bodies[0] == policy.openrouter_body(ROUTE, PAGE.pdf)
    assert api.headers[0]["Authorization"] == "Bearer sk-or-test"


def test_retries_429_then_succeeds(monkeypatch, settings):
    install(monkeypatch, Resp(429, headers={"Retry-After": "1"}), ok("text"))
    assert openrouter.parse_page(settings, PAGE)[0] == "text"


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_non_retryable_status_stops_at_once(monkeypatch, settings, status):
    api = install(monkeypatch, Resp(status, {"error": {"message": "no"}}), ok("never"))
    with pytest.raises(openrouter.FatalParseError):
        openrouter.parse_page(settings, PAGE)
    assert len(api.bodies) == 1


def test_another_provider_or_model_is_fatal(monkeypatch, settings):
    install(monkeypatch, ok("t", provider="SomeHost"))
    with pytest.raises(openrouter.FatalParseError, match="provider"):
        openrouter.parse_page(settings, PAGE)
    install(monkeypatch, ok("t", model="anthropic/claude-sonnet-5"))
    with pytest.raises(openrouter.FatalParseError, match="served"):
        openrouter.parse_page(settings, PAGE)


def test_truncation_retries_then_fails_the_page(monkeypatch, settings):
    install(monkeypatch, *[ok("half", finish="max_tokens")] * 3)
    with pytest.raises(openrouter.PageError, match="page 4"):
        openrouter.parse_page(settings, PAGE)


def test_refusal_is_a_page_failure_not_a_fallback(monkeypatch, settings):
    install(monkeypatch, *[ok("", finish="refusal")] * 3)
    with pytest.raises(openrouter.PageError, match="refusal"):
        openrouter.parse_page(settings, PAGE)


def test_empty_output_on_a_page_with_text_is_retried(monkeypatch, settings):
    install(monkeypatch, ok(""), ok("recovered"))
    assert openrouter.parse_page(settings, PAGE)[0] == "recovered"


def test_html_table_is_retried_once_then_kept(monkeypatch, settings):
    install(monkeypatch, ok("<table></table>"), ok("<table>2</table>"))
    assert openrouter.parse_page(settings, PAGE)[0] == "<table>2</table>"
    install(monkeypatch, ok("<table></table>"), ok("| a |\n|---|\n| 1 |"))
    assert openrouter.parse_page(settings, PAGE)[0].startswith("| a |")


def test_wrapping_fence_is_removed(monkeypatch, settings):
    install(monkeypatch, ok("```markdown\n# T\n```"))
    assert openrouter.parse_page(settings, PAGE)[0] == "# T"


def _pages(n, blank=()):
    return [SourcePage(i, b"%PDF-" + bytes([i]), 900, i in blank) for i in range(1, n + 1)]


def test_document_stitches_by_page_number_and_skips_blanks(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(4, blank={2}))
    sent = []

    def fake(s, p):
        sent.append(p.number)
        return f"text {p.number}", 0.01
    monkeypatch.setattr(document, "parse_page", fake)
    full, bounds = document.parse_document(b"%PDF-")
    assert sorted(sent) == [1, 3, 4]
    assert full == "text 1\n\ntext 3\n\ntext 4"
    assert [b["page"] for b in bounds] == [1, 3, 4]


def test_one_failed_page_fails_the_document(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(3))

    def fake(s, p):
        if p.number == 2:
            raise openrouter.PageError("page 2: refusal")
        return "ok", 0.0
    monkeypatch.setattr(document, "parse_page", fake)
    with pytest.raises(openrouter.PageError, match="page 2"):
        document.parse_document(b"%PDF-")


def test_oversized_page_is_refused_before_any_call(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    big = SourcePage(1, b"x" * (policy.MAX_PAGE_PDF_BYTES + 1), 900, False)
    monkeypatch.setattr(document, "split_pages", lambda c: [big])
    monkeypatch.setattr(document, "parse_page", lambda s, p: pytest.fail("called"))
    with pytest.raises(RuntimeError, match="page 1 is"):
        document.parse_document(b"%PDF-")


def test_missing_key_refuses_to_start():
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("")))
    document.check_parse_config(Settings(parse_backend="pypdf"))  # no key needed
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_openrouter.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `worker/parsing/openrouter.py`:**

```python
"""One page through OpenRouter, pinned to Anthropic's first-party endpoint.

  retryable (408/409/429/5xx, network): back off (honouring Retry-After), retry
  page problem (truncated, refused, empty on a page with text): retry
  fatal (other 4xx; a different model or provider served it): stop the
    document now. Retrying a bad key or an exhausted budget repeats the failure,
    and a page from another model would break corpus consistency.
"""
import logging
import random
import time

import requests

from worker.parsing import policy
from worker.parsing.pages import SourcePage

logger = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_BACKOFF_S = 60.0
_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}


class FatalParseError(RuntimeError):
    """Retrying cannot help; stop the whole document."""


class PageError(RuntimeError):
    """A page still failed after all its attempts."""


class _Retryable(Exception):
    def __init__(self, reason: str, retry_after: str | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


def _auth_header(settings) -> str:
    # Never an f-string on the SecretStr itself: that renders '**********'.
    return f"Bearer {settings.openrouter_api_key.get_secret_value()}"


def _backoff(attempt: int, retry_after: str | None) -> None:
    try:
        delay = float(retry_after) if retry_after else 2 ** attempt + random.random()
    except ValueError:
        delay = 2 ** attempt + random.random()
    time.sleep(min(delay, MAX_BACKOFF_S))


def _call(settings, page: SourcePage) -> tuple[str, str, float]:
    """One request -> (raw text, finish, cost). Raises _Retryable or FatalParseError."""
    r = requests.post(API, headers={"Authorization": _auth_header(settings)},
                      json=policy.openrouter_body(settings.parse_openrouter_model, page.pdf),
                      timeout=settings.parse_page_timeout_s)
    if r.status_code in RETRYABLE_STATUS:
        raise _Retryable(f"HTTP {r.status_code}", r.headers.get("Retry-After"))
    if r.status_code != 200:
        raise FatalParseError(f"OpenRouter HTTP {r.status_code}: {r.text[:300]}")
    body = r.json()
    served = body.get("model") or ""
    if served != settings.parse_openrouter_model:
        raise FatalParseError(f"OpenRouter served {served!r}, not {settings.parse_openrouter_model!r}")
    if (body.get("provider") or "").lower() != "anthropic":
        raise FatalParseError(f"page served by provider {body.get('provider')!r}, not Anthropic")
    choice = (body.get("choices") or [{}])[0]
    native = choice.get("native_finish_reason")
    finish = _FINISH.get(native, native) if native else (choice.get("finish_reason") or "unknown")
    text = (choice.get("message") or {}).get("content") or ""
    return text, finish, float((body.get("usage") or {}).get("cost") or 0.0)


def parse_page(settings, page: SourcePage) -> tuple[str, float]:
    """-> (normalized text, billed cost). Raises PageError or FatalParseError."""
    last, cost, html_retried = "no attempt made", 0.0, False
    attempts = settings.parse_page_attempts
    for attempt in range(1, attempts + 1):
        try:
            raw, finish, c = _call(settings, page)
        except _Retryable as exc:
            last = str(exc)
            _backoff(attempt, exc.retry_after)
            continue
        except requests.RequestException as exc:
            last = type(exc).__name__
            _backoff(attempt, None)
            continue
        cost += c
        text = policy.normalize(raw)
        problem = policy.page_problem(text, finish, page.layer_chars)
        if problem:
            last = problem
            continue
        if policy.has_html_table(text) and not html_retried and attempt < attempts:
            html_retried, last = True, "HTML table"
            continue
        if policy.has_html_table(text):
            logger.warning("page %d: HTML table kept after one retry", page.number)
        return text, cost
    raise PageError(f"page {page.number}: {last} after {attempts} attempts")
```

  The served-model check is an exact match. If the Task 11 gate (stage 1) shows that Chat Completions echoes a dated variant of the route, widen the check to that exact string, never to a prefix.

- [ ] **Step 4: Create `worker/parsing/document.py`:**

```python
"""A whole document under the parse policy: pages in parallel, all or nothing."""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.config import get_settings
from worker.parsing import policy
from worker.parsing.openrouter import parse_page
from worker.parsing.pages import split_pages, stitch

logger = logging.getLogger(__name__)


def check_parse_config(settings) -> None:
    """At worker start: a misconfigured parser stops the worker rather than
    failing every job it claims."""
    if settings.parse_backend == "sonnet" and not settings.openrouter_api_key.get_secret_value():
        raise SystemExit("PARSE_BACKEND=sonnet requires OPENROUTER_API_KEY; refusing to start")


def parse_document(content: bytes) -> tuple[str, list]:
    settings = get_settings()
    pages = split_pages(content)
    for p in pages:
        if len(p.pdf) > policy.MAX_PAGE_PDF_BYTES:
            raise RuntimeError(
                f"page {p.number} is {len(p.pdf) / 1048576:.1f} MB as a single-page PDF, "
                f"over the {policy.MAX_PAGE_PDF_BYTES / 1048576:.0f} MB request limit")
    todo = [p for p in pages if not p.blank]
    stop = threading.Event()
    texts: dict[int, str] = {}
    cost = 0.0

    def run(page):
        if stop.is_set():
            return page.number, None, 0.0
        text, c = parse_page(settings, page)
        return page.number, text, c

    with ThreadPoolExecutor(max_workers=settings.parse_concurrency) as pool:
        futures = [pool.submit(run, p) for p in todo]
        try:
            for f in as_completed(futures):
                number, text, c = f.result()
                cost += c
                if text is not None:
                    texts[number] = text
        except Exception:
            # Fail the document: nothing partial is stored, and pages not yet
            # started are not paid for.
            stop.set()
            for f in futures:
                f.cancel()
            raise
    logger.info("sonnet parse: %d pages (%d blank, skipped), %d sent, billed $%.4f",
                len(pages), len(pages) - len(todo), len(todo), cost)
    return stitch(texts)
```

- [ ] **Step 5: Add the startup check to `worker/main.py`.** After `settings = get_settings()` (line 116), add:

```python
    from worker.parsing.document import check_parse_config
    check_parse_config(settings)
```

- [ ] **Step 6: Run the tests.** Run: `PY -m pytest tests/test_parse_openrouter.py -v`. Expected: PASS.

- [ ] **Step 7: Commit.** `git add search-service/worker search-service/tests/test_parse_openrouter.py && git commit -m "feat(parse): OpenRouter page client and page-parallel document parser"`

### Task 7: Parse stage — dispatch, re-use rule, original stamps kept; Mistral deleted

**Files:** Modify `search-service/worker/stages/parse.py`; Test `search-service/tests/test_worker_stages.py`, `search-service/tests/test_worker_pipeline.py`

The new cache rule: **stored text is re-used whenever its `parsed_content_hash` equals the document's `content_hash` and it came from a model parser (`mistral` or `sonnet`, any model or version), or from the current backend.** It is not re-used when the bytes changed, when `FORCE_REPARSE=true`, or when the stamp was cleared (`reingest_all --reparse`). On a hit, the row keeps the stamps it already had, so Mistral text stays labelled `mistral`.

- [ ] **Step 1: Write the failing tests.** Edit the cache tests in `tests/test_worker_stages.py`, reusing that file's scratch-DB fixtures and its `_setup_pdf` / `_stamps` helpers, and add `from worker.parsing.policy import POLICY_VERSION` at the top.
  - Replace the backend-flip test (around line 778) with these four tests:

These use the class's existing helpers: `_setup_pdf` (sets env, returns nothing), `_count_llm`, `_forbid_parse` (fails on any parse or PDF load), `_stamps` (returns `(parsed_hash, backend, model, full_text)`), and the module-level `_insert_document` (content_hash `abc123`).

```python
    def _seed(self, tmp_path, monkeypatch, stages_test_db, text, backend, model, parsed_hash="abc123"):
        self._setup_pdf(tmp_path, monkeypatch, backend="sonnet")
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        self._count_llm(monkeypatch, [])
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_document(conn, s3_key="documents/sample.pdf")
            conn.execute(
                """INSERT INTO document_texts (document_id, full_text, page_boundaries, char_count,
                                               parsed_content_hash, parse_backend, parse_model)
                   VALUES (%s, %s, '[]', %s, %s, %s, %s)""",
                (doc_id, text, len(text), parsed_hash, backend, model))
        return doc_id

    def test_mistral_text_is_reused_under_sonnet_and_keeps_its_stamp(self, tmp_path, stages_test_db, monkeypatch):
        """Existing Mistral text is re-used, not re-parsed, and stays labelled mistral."""
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db,
                            "mistral text", "mistral", "mistral-ocr-latest")
        self._forbid_parse(monkeypatch)
        from worker.stages.parse import run
        run(doc_id)
        assert self._stamps(stages_test_db, doc_id) == (
            "abc123", "mistral", "mistral-ocr-latest", "mistral text")

    def test_pypdf_text_is_not_reused_under_sonnet(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "layer text", "pypdf", "")
        monkeypatch.setattr("worker.stages.parse._parse_pdf",
                            lambda c: ("sonnet text", [{"page": 1, "end_pos": 11}]))
        from worker.stages.parse import run
        run(doc_id)
        assert self._stamps(stages_test_db, doc_id) == (
            "abc123", "sonnet", f"claude-sonnet-5-5+{POLICY_VERSION}", "sonnet text")

    def test_policy_bump_does_not_reparse(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db,
                            "p1 text", "sonnet", "claude-sonnet-5-5+p1")
        monkeypatch.setattr("worker.parsing.policy.POLICY_VERSION", "p2")
        self._forbid_parse(monkeypatch)
        from worker.stages.parse import run
        run(doc_id)
        assert self._stamps(stages_test_db, doc_id)[2] == "claude-sonnet-5-5+p1"

    def test_cleared_stamp_reparses(self, tmp_path, stages_test_db, monkeypatch):
        """What reingest_all --reparse does: a NULL parsed_content_hash misses."""
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db,
                            "mistral text", "mistral", "mistral-ocr-latest", parsed_hash=None)
        monkeypatch.setattr("worker.stages.parse._parse_pdf",
                            lambda c: ("sonnet text", [{"page": 1, "end_pos": 11}]))
        from worker.stages.parse import run
        run(doc_id)
        assert self._stamps(stages_test_db, doc_id)[1:] == (
            "sonnet", f"claude-sonnet-5-5+{POLICY_VERSION}", "sonnet text")
```

    The model-upgrade test around line 807 is superseded by `test_policy_bump_does_not_reparse`, so delete it.
  - Delete the shrink-stamp test (around line 884), the `select_targets` class (around line 1001), and `FakeMistralBatchAPI` with its tests (around lines 1073–1260).
  - In `tests/test_worker_pipeline.py` around line 527: set `PARSE_BACKEND=sonnet` and `OPENROUTER_API_KEY=test-key`, monkeypatch `worker.stages.parse._parse_pdf`, and say "sonnet" in the docstring.

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_backend.py tests/test_worker_stages.py tests/test_worker_pipeline.py -v`. The DB-backed tests need the local Postgres from `./scripts/local-bootstrap.sh`; start it rather than accept skips. Expected: FAIL.

- [ ] **Step 3: Edit `worker/stages/parse.py`.**
  - Delete lines 61–92 (the `MISTRAL_*` constants, `SHRINK_POLICY_TAG`, `_mb`) and lines 285–574 (every Mistral, shrink and split function). Drop `import subprocess` if it is unused.
  - Add, after `_DOI_RE`:

```python
# Text from these backends is re-used whenever the document's bytes are
# unchanged, whatever model or policy version produced it. Re-parsing is
# deliberate: `reingest_all --ids <id> --reparse` (clears the stamp) or
# FORCE_REPARSE=true. 'mistral' is data only: the backend was removed
# 2026-12, and its rows are kept until someone chooses to re-parse them.
REUSABLE_BACKENDS = frozenset({"mistral", "sonnet"})
```

  - Replace `_parse_pdf`, `_parse_model` and `_cached_parse` with:

```python
def _parse_pdf(content: bytes) -> tuple[str, list]:
    if get_settings().parse_backend == "sonnet":
        from worker.parsing import document
        return document.parse_document(content)
    return _parse_pdf_pypdf(content)


def _parse_model(settings) -> str:
    """The stamp for NEWLY parsed text: '<model>+<policy version>' for sonnet,
    empty for pypdf. Recorded for provenance; it does not decide re-use."""
    if settings.parse_backend != "sonnet":
        return ""
    from worker.parsing.policy import POLICY_VERSION
    return f"{settings.parse_model}+{POLICY_VERSION}"


def _cached_parse(conn, doc) -> tuple[str, list, str, str] | None:
    """Re-usable stored text and its ORIGINAL stamps, or None (parse afresh).

    Re-used when the stored text was parsed from these exact bytes
    (parsed_content_hash == content_hash) by a model parser, or by the current
    backend. Misses on changed bytes, a NULL stamp (CSV-era rows, or
    reingest_all --reparse), pypdf text under a model backend, empty text, and
    FORCE_REPARSE=true.
    """
    settings = get_settings()
    if settings.force_reparse or not doc.get("content_hash"):
        return None
    row = conn.execute(
        """SELECT full_text, page_boundaries, parsed_content_hash, parse_backend, parse_model
           FROM document_texts WHERE document_id = %s""",
        (doc["id"],),
    ).fetchone()
    if row is None:
        return None
    full_text, boundaries, parsed_hash, backend, model = row
    if parsed_hash is None or parsed_hash != doc["content_hash"]:
        return None
    if backend not in REUSABLE_BACKENDS and backend != settings.parse_backend:
        return None
    if not (full_text or "").strip():
        return None
    return full_text, list(boundaries or []), backend, model or ""
```

  - In `run()`:
    - Replace `full_text, boundaries = cached` with `full_text, boundaries, kept_backend, kept_model = cached`.
    - Initialise `kept_backend = kept_model = None` before the `if cached is not None:` line.
    - Change the log line to `f"{doc['external_id']}: parse cache hit ({kept_backend}), re-using stored text"`.
    - Replace the `was_shrunk` / `stamp_model` block (lines 759–769) with:

```python
        # A re-used row keeps the stamps it had: Mistral text stays labelled
        # 'mistral' so the corpus never claims a parser that did not run.
        if kept_backend is not None:
            stamp_backend, stamp_model = kept_backend, kept_model
        else:
            stamp_backend, stamp_model = settings.parse_backend, _parse_model(settings)
```

    - Change the INSERT's parameters `settings.parse_backend if stamp_hash else None` to `stamp_backend if stamp_hash else None`.
  - Update the module docstring's parse-cache paragraph to describe the re-use rule above.

- [ ] **Step 4: Run the parse tests.** Run: `PY -m pytest tests/test_parse_backend.py tests/test_parse_policy.py tests/test_parse_pages.py tests/test_parse_openrouter.py tests/test_worker_stages.py tests/test_worker_pipeline.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git add -A search-service && git commit -m "feat(parse): Sonnet dispatch; re-use stored text with its original stamps; remove Mistral"`

### Task 8: Deliberate re-parse — `reingest_all --reparse`

**Files:** Modify `search-service/scripts/reingest_all.py`; Test `search-service/tests/test_reingest_all_script.py`

- [ ] **Step 1: Write the failing tests.** Append to `tests/test_reingest_all_script.py`, using its `stub_pool` fixture. It returns `(conn, enqueued)`, and `conn.queries` holds `(normalized_sql, params)`.

```python
def test_reparse_requires_ids():
    with pytest.raises(SystemExit):
        ra.main(["--reparse"])


def test_reparse_clears_the_stamp_of_only_the_selected_docs(stub_pool):
    conn, enqueued = stub_pool([("doc-b",)])
    assert ra.reingest_all(["doc-b"], reparse=True) == 1
    clear = [(s, p) for s, p in conn.queries if s.startswith("UPDATE document_texts")]
    assert len(clear) == 1
    sql, params = clear[0]
    assert "parsed_content_hash = NULL" in sql and "ANY(%s)" in sql
    assert params == (["doc-b"],)          # the SELECTed ids, never the corpus
    assert enqueued == ["doc-b"]


def test_no_reparse_flag_touches_no_stamps(stub_pool):
    conn, _ = stub_pool([("doc-b",)])
    ra.reingest_all(["doc-b"])
    assert not any(s.startswith("UPDATE") for s, _ in conn.queries)
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_reingest_all_script.py -v`. Expected: FAIL (`reparse` is an unexpected keyword).

- [ ] **Step 3: Implement it.** Change `reingest_all` to take `reparse: bool = False`. When it is true, before the enqueue loop and on the same connection, run:

```python
        if reparse:
            # Clear the cache stamp so the parse stage misses and re-parses with
            # the current backend. The old text keeps serving until the new
            # parse is written. Only the named documents; never the corpus.
            conn.execute("UPDATE document_texts SET parsed_content_hash = NULL "
                         "WHERE document_id = ANY(%s)", (doc_ids,))
```

  In `_parse_args`, add `parser.add_argument("--reparse", action="store_true", help="re-parse the named documents with the current parser (costs money); requires --ids")`. In `main`, call `parser.error("--reparse requires --ids")` when `args.reparse and args.ids is None`, which raises `SystemExit`. Restructure `main` so the parser object is available there. Pass `reparse=args.reparse` through, and add `--reparse` to the docstring's Run lines.

- [ ] **Step 4: Run the tests.** Run: `PY -m pytest tests/test_reingest_all_script.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git add search-service/scripts/reingest_all.py search-service/tests/test_reingest_all_script.py && git commit -m "feat(reingest): --reparse for deliberate, per-document re-parsing"`

### Task 9: Remove the rest of Mistral and Ghostscript

**Files:** Delete `search-service/scripts/batch_ocr.py`, `search-service/tests/test_batch_ocr_script.py`; Modify `search-service/scripts/parse_fixture.py`, `search-service/Dockerfile`, `search-service/tests/test_dockerfile_worker.py`, `.github/workflows/pr-check.yml`, `.env.example`, `search-service/tests/test_settings_secrets.py`, `search-service/tests/test_model_pins.py`

- [ ] **Step 1: Update the secret test.** In `tests/test_settings_secrets.py`, rename `SENTINEL_MISTRAL` to `SENTINEL_OPENROUTER = "sk-or-SENTINEL-openrouter-value-do-not-render"` and pass `openrouter_api_key=`. Replace the two Mistral tests with:

```python
def test_missing_openrouter_key_is_still_falsy():
    assert not Settings(openrouter_api_key="").openrouter_api_key.get_secret_value()


def test_openrouter_auth_header_carries_the_real_key_not_the_mask():
    from worker.parsing.openrouter import _auth_header
    assert _auth_header(_settings_with_secrets()) == f"Bearer {SENTINEL_OPENROUTER}"
```

- [ ] **Step 2: Add the pin test.** Append to `tests/test_model_pins.py`:

```python
def test_parser_routes_name_the_same_model():
    """The stamp records parse_model; the worker calls parse_openrouter_model.
    They must be one model, or rows would name a model the worker never called."""
    s = get_settings()
    assert re.fullmatch(r"claude-sonnet-\d+(-\d+)?", s.parse_model), s.parse_model
    expected = "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", s.parse_model)
    assert s.parse_openrouter_model == expected
```

- [ ] **Step 3: Delete the leftovers.**

```bash
git rm search-service/scripts/batch_ocr.py search-service/tests/test_batch_ocr_script.py
grep -n -i "ghostscript\|\bgs\b" search-service/Dockerfile search-service/tests/test_dockerfile_worker.py .github/workflows/pr-check.yml
```

  Then:
  - Remove `ghostscript` from the Dockerfile's apt line and its comment (line 18 area).
  - Delete the Ghostscript test in `test_dockerfile_worker.py` (line 114 area).
  - Delete the Ghostscript install step in `pr-check.yml` (line 167 area).
  - In `parse_fixture.py`, delete `parse_mistral`, its dict entry, and its docstring line.
  - In `.env.example`, replace lines 99–101 with:

```
# PARSE_BACKEND=pypdf                # pypdf | sonnet
# OPENROUTER_API_KEY=                # required when PARSE_BACKEND=sonnet (WRI org key)
```

- [ ] **Step 4: Run the full suite and check for leftovers.** Run: `PY -m pytest tests/ -q`. Expected: PASS. Then: `git grep -n -i mistral -- search-service ':!search-service/data'`. Expected: only the `REUSABLE_BACKENDS` comment and value, plus historical comments.

- [ ] **Step 5: Commit.** `git add -A && git commit -m "chore(parse): drop the Mistral batch script, fixture mode, and Ghostscript"`

### Task 10: Upload copy

**Files:** Modify `src/app/api/admin/intake/route.ts:15-31`, `src/app/admin/upload/page.tsx:55-59,328-330`

- [ ] **Step 1: Rewrite the comments and help text.** Keep `MAX_FILE_BYTES = 100MB`, because the route buffers uploads in memory and production's app task has 1024 MB. Replace the comment citing Mistral's 50 MB limit in both files with:

```ts
// 100MB. The parser no longer limits document size: it sends one page per
// request (search-service/worker/parsing/), refusing only a single page over
// ~22MB. This cap exists because this route buffers the whole upload in memory.
```

  In `page.tsx`, change the help text to "Select one or more PDF files (max 100MB each)."

- [ ] **Step 2: Run the JS checks.** Run: `npm run lint && npm test -- --silent`. Expected: PASS. Update any test that asserts the old text.

- [ ] **Step 3: Commit.** `git add src && git commit -m "docs(upload): the parser has no document-size cap; 100MB is a memory cap"`

### Task 10A: Add the Anthropic SDK (Batch script and gate only)

**Files:** Modify `search-service/requirements.in`, regenerated `search-service/requirements.txt`

- [ ] **Step 1: Find the current release.** Run `PY -m pip index versions anthropic` and note the top version, V.
- [ ] **Step 2: Add the dependency.** Add `anthropic>=V   # scripts/batch_parse.py: one-time Batch rebuild` to `requirements.in`, next to `openai`.
- [ ] **Step 3: Recompile the pins.** Run `search-service/scripts/compile-requirements.sh`. Expected: `requirements.txt` gains `anthropic==…` and its dependencies. Never hand-edit the `.txt`.
- [ ] **Step 4: Install locally.** Run `PY -m pip install -r search-service/requirements.txt && PY -c "import anthropic; print(anthropic.__version__)"`.
- [ ] **Step 5: Commit.** `git add search-service/requirements.in search-service/requirements.txt && git commit -m "build: add the anthropic SDK for the one-time Batch rebuild"`

### Task 10B: The one-time Batch rebuild script

**Files:** Create `search-service/scripts/batch_parse.py`; Test `search-service/tests/test_batch_parse_script.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_batch_parse_script.py`. They cover the pure parts; DB and API calls are stubbed.

```python
import json

import pytest

from scripts import batch_parse as bp
from worker.parsing import pages, policy


def test_custom_id_round_trips_and_fits_the_api_pattern():
    h = "ab" * 32
    cid = bp.custom_id(h, 123)
    assert len(cid) <= 64 and all(c.isalnum() or c in "-_" for c in cid)
    assert bp.parse_custom_id(cid) == (h[:40], 123)


def test_requests_are_chunked_under_the_batch_limits():
    reqs = [{"custom_id": f"r{i}", "params": {"x": "y" * 1000}} for i in range(50)]
    chunks = bp.chunk_requests(reqs, max_bytes=10_000, max_count=20)
    assert sum(len(c) for c in chunks) == 50
    assert all(len(c) <= 20 for c in chunks)
    assert all(len(json.dumps(c)) <= 10_000 for c in chunks)


def test_request_params_are_the_policy_params():
    req = bp.page_request("ab" * 32, pages.SourcePage(3, b"%PDF-x", 10, False), "claude-sonnet-5-5")
    assert req["params"] == policy.anthropic_params("claude-sonnet-5-5", b"%PDF-x")


def test_assemble_matches_the_worker_stitch_and_validation():
    doc = {"pages": 3, "blank": [2], "layer_chars": {"1": 900, "3": 900}}
    full, bounds, problems = bp.assemble_doc(doc, {1: ("stop", "```\none\n```"), 3: ("stop", "three")})
    assert problems == []
    assert (full, bounds) == pages.stitch({1: "one", 3: "three"})


def test_assemble_refuses_a_document_with_a_bad_or_missing_page():
    doc = {"pages": 2, "blank": [], "layer_chars": {"1": 900, "2": 900}}
    _, _, problems = bp.assemble_doc(doc, {1: ("refusal", "")})
    assert any("page 1" in p for p in problems) and any("page 2" in p for p in problems)


def test_every_step_refuses_a_changed_policy(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"fingerprint": "old", "docs": {}}))
    with pytest.raises(SystemExit, match="policy changed"):
        bp.load_manifest(tmp_path)


def test_submit_refuses_over_budget():
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=40_000, budget_usd=100.0)
```

- [ ] **Step 2: Run them to see them fail.** Run `PY -m pytest tests/test_batch_parse_script.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `scripts/batch_parse.py`:**

```python
"""One-time Sonnet re-parse of an environment's existing documents through the
Anthropic Message Batches API (half the per-token price of the worker's
OpenRouter path), written as document_texts rows the worker then re-uses.

Same parse policy as the worker (worker/parsing/policy.py, pages.py): same
model, prompt, budget, effort, page split, blank rule and validation. Rows are
stamped as the worker stamps (parse_backend='sonnet',
parse_model='<model>+<POLICY_VERSION>'), and the parse stage re-uses any
sonnet row whose bytes match, so a re-ingest makes no parser call. Every step
re-checks the policy fingerprint and refuses to mix two policies in one run.

Steps (resumable; state lives in WORK, a durable directory outside the repo):
  plan WORK --bucket B [--ids-file F]   select, download, split, estimate (read-only DB)
  submit WORK --budget-usd N            send every pending page (spends money)
  fetch WORK                            wait for batches; store raw results
  retry WORK --budget-usd N             resubmit errored/expired/failed pages
  assemble WORK                         per-document text; list incomplete docs
  load WORK [--apply] [--batch-size N]  write texts + enqueue re-ingest, N docs
                                        at a time, waiting for each group

Key: the Anthropic SDK reads ANTHROPIC_API_KEY or an `ant auth login` profile.
Never put the key in a file, a command line, or this repository.

DB-touching steps (plan, load) go through the environment helper, which cds to
the repo root, hence the inner cd:
  ./scripts/with-remote-env.sh production bash -c \
    'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/WORK --bucket askwri-data'
"""
import argparse
import json
import sys
import time
from pathlib import Path

from app.env import load_env

load_env()  # same bootstrap as worker/main.py (boto3 reads os.environ)

from app.config import get_settings  # noqa: E402
from worker.parsing import pages as pg, policy  # noqa: E402

# Estimate for the budget gate only: half the dense-page OpenRouter rate
# ($23 per 1,000 pages), so on the high side. `fetch` reports real spend.
EST_USD_PER_PAGE = 0.0115
BATCH_MAX_BYTES = 200 * 1024 * 1024   # API limit 256 MB; headroom for framing
BATCH_MAX_COUNT = 90_000              # API limit 100,000
USD_PER_MTOK_IN, USD_PER_MTOK_OUT = 1.0, 5.0   # Sonnet 5.5 batch rates


def stamp_model() -> str:
    return f"{get_settings().parse_model}+{policy.POLICY_VERSION}"


def custom_id(content_hash: str, page: int) -> str:
    return f"h{content_hash[:40]}-p{page}"


def parse_custom_id(cid: str) -> tuple[str, int]:
    h, p = cid[1:].rsplit("-p", 1)
    return h, int(p)


def page_request(content_hash: str, page: pg.SourcePage, model: str) -> dict:
    return {"custom_id": custom_id(content_hash, page.number),
            "params": policy.anthropic_params(model, page.pdf)}


def chunk_requests(reqs: list, max_bytes: int = BATCH_MAX_BYTES,
                   max_count: int = BATCH_MAX_COUNT) -> list[list]:
    chunks, cur, size = [], [], 2
    for r in reqs:
        n = len(json.dumps(r)) + 2
        if cur and (size + n > max_bytes or len(cur) >= max_count):
            chunks.append(cur)
            cur, size = [], 2
        cur.append(r)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def check_budget(pages_to_send: int, budget_usd: float) -> float:
    est = pages_to_send * EST_USD_PER_PAGE
    if est > budget_usd:
        raise SystemExit(f"estimated ${est:,.0f} for {pages_to_send} pages exceeds the "
                         f"budget ${budget_usd:,.0f}; nothing submitted")
    return est


def load_manifest(work: Path) -> dict:
    m = json.loads((work / "manifest.json").read_text())
    if m["fingerprint"] != policy.fingerprint():
        raise SystemExit("the parse policy changed since `plan` ran; start a new WORK dir")
    return m


def _save(directory: Path, name: str, obj) -> None:
    tmp = directory / f".{name}.tmp"
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    tmp.replace(directory / name)


def cmd_plan(work: Path, bucket: str, ids_file: str | None) -> None:
    import boto3

    from app.db import get_pool
    (work / "pdfs").mkdir(parents=True, exist_ok=True)
    ids = [l.strip() for l in Path(ids_file).read_text().splitlines() if l.strip()] if ids_file else None
    sql = """SELECT DISTINCT ON (content_hash) id::text, external_id, content_hash, s3_key
             FROM documents
             WHERE status <> 'withdrawn' AND content_hash IS NOT NULL AND s3_key IS NOT NULL"""
    params: tuple = ()
    if ids is not None:
        sql += " AND id = ANY(%s::uuid[])"
        params = (ids,)
    sql += " ORDER BY content_hash, updated_at DESC"
    with get_pool().connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    s3 = boto3.client("s3")
    docs, skipped = {}, []
    for doc_id, ext, h, key in rows:
        path = work / "pdfs" / f"{h}.pdf"
        if not path.exists():
            try:
                path.write_bytes(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            except s3.exceptions.NoSuchKey:
                skipped.append((ext, "PDF missing in S3"))
                continue
        split = pg.split_pages(path.read_bytes())
        too_big = [p.number for p in split if len(p.pdf) > policy.MAX_PAGE_PDF_BYTES]
        if too_big:
            skipped.append((ext, f"pages over the request limit: {too_big}"))
            continue
        docs[h] = {"document_id": doc_id, "external_id": ext, "pages": len(split),
                   "blank": [p.number for p in split if p.blank],
                   "layer_chars": {str(p.number): p.layer_chars for p in split}}
    send = sum(d["pages"] - len(d["blank"]) for d in docs.values())
    _save(work, "manifest.json", {"fingerprint": policy.fingerprint(), "stamp": stamp_model(),
                                  "docs": docs, "skipped": skipped})
    print(f"{len(docs)} documents, {send} pages to send, "
          f"{sum(len(d['blank']) for d in docs.values())} blank pages skipped, "
          f"{len(skipped)} documents skipped; estimate ${send * EST_USD_PER_PAGE:,.0f}")


def _pending(work: Path, m: dict, only: set[str] | None) -> list:
    model = get_settings().parse_model
    reqs = []
    for h in m["docs"]:
        for p in pg.split_pages((work / "pdfs" / f"{h}.pdf").read_bytes()):
            if p.blank:
                continue
            if only is None or custom_id(h, p.number) in only:
                reqs.append(page_request(h, p, model))
    return reqs


def _submit(work: Path, reqs: list, budget_usd: float) -> None:
    import anthropic
    check_budget(len(reqs), budget_usd)
    client = anthropic.Anthropic()
    state_path = work / "batches.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else []
    for chunk in chunk_requests(reqs):
        b = client.messages.batches.create(requests=chunk)
        state.append({"id": b.id, "count": len(chunk), "fetched": False})
        _save(work, "batches.json", state)
        print(f"submitted {b.id}: {len(chunk)} pages")


def cmd_submit(work: Path, budget_usd: float) -> None:
    m = load_manifest(work)
    if (work / "batches.json").exists():
        raise SystemExit("already submitted; use `fetch` / `retry`")
    _submit(work, _pending(work, m, None), budget_usd)


def _results(work: Path) -> dict[str, dict]:
    """Latest result per custom_id across every fetched batch, in fetch order."""
    out = {}
    for f in sorted((work / "results").glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        for line in f.read_text().splitlines():
            r = json.loads(line)
            out[r["custom_id"]] = r
    return out


def cmd_retry(work: Path, budget_usd: float) -> None:
    m = load_manifest(work)
    res = _results(work)
    bad = set()
    for h, d in m["docs"].items():
        for n in range(1, d["pages"] + 1):
            if n in d["blank"]:
                continue
            cid = custom_id(h, n)
            r = res.get(cid)
            if r is None or r["type"] != "succeeded" or policy.page_problem(
                    policy.normalize(r["text"]), r["finish"], d["layer_chars"][str(n)]):
                bad.add(cid)
    print(f"{len(bad)} pages to resubmit")
    if bad:
        _submit(work, _pending(work, m, bad), budget_usd)


def cmd_fetch(work: Path) -> None:
    import anthropic
    client = anthropic.Anthropic()
    (work / "results").mkdir(exist_ok=True)
    state = json.loads((work / "batches.json").read_text())
    tokens_in = tokens_out = 0
    for b in state:
        if b["fetched"]:
            continue
        while client.messages.batches.retrieve(b["id"]).processing_status != "ended":
            print(f"{b['id']}: processing; waiting 60s", flush=True)
            time.sleep(60)
        lines = []
        for r in client.messages.batches.results(b["id"]):
            row = {"custom_id": r.custom_id, "type": r.result.type, "finish": None, "text": ""}
            if r.result.type == "succeeded":
                msg = r.result.message
                row["finish"] = {"end_turn": "stop", "max_tokens": "length"}.get(
                    msg.stop_reason, msg.stop_reason)
                row["text"] = "".join(c.text for c in msg.content if c.type == "text")
                tokens_in += msg.usage.input_tokens
                tokens_out += msg.usage.output_tokens
            lines.append(json.dumps(row, ensure_ascii=False))
        (work / "results" / f"{b['id']}.jsonl").write_text("\n".join(lines))
        b["fetched"] = True
        _save(work, "batches.json", state)
    usd = tokens_in / 1e6 * USD_PER_MTOK_IN + tokens_out / 1e6 * USD_PER_MTOK_OUT
    print(f"fetched; this run billed about ${usd:,.2f} ({tokens_in:,} in / {tokens_out:,} out)")


def assemble_doc(d: dict, results: dict[int, tuple[str, str]]) -> tuple[str, list, list]:
    """results: {page: (finish, raw text)} -> (full_text, boundaries, problems)."""
    texts, problems = {}, []
    for n in range(1, d["pages"] + 1):
        if n in d["blank"]:
            continue
        if n not in results:
            problems.append(f"page {n}: no result")
            continue
        finish, raw = results[n]
        text = policy.normalize(raw)
        problem = policy.page_problem(text, finish, d["layer_chars"][str(n)])
        if problem:
            problems.append(f"page {n}: {problem}")
        texts[n] = text
    full, bounds = pg.stitch(texts)
    return full, bounds, problems


def cmd_assemble(work: Path) -> None:
    m = load_manifest(work)
    res = _results(work)
    (work / "texts").mkdir(exist_ok=True)
    done, incomplete, html = 0, [], 0
    for h, d in m["docs"].items():
        per_page = {}
        for n in range(1, d["pages"] + 1):
            r = res.get(custom_id(h, n))
            if r and r["type"] == "succeeded":
                per_page[n] = (r["finish"], r["text"])
        full, bounds, problems = assemble_doc(d, per_page)
        if problems:
            incomplete.append({"external_id": d["external_id"], "problems": problems[:5]})
            continue
        html += policy.has_html_table(full)
        _save(work / "texts", f"{h}.json", {"full_text": full, "page_boundaries": bounds})
        done += 1
    _save(work, "incomplete.json", incomplete)
    print(f"{done} documents assembled, {len(incomplete)} incomplete (incomplete.json), "
          f"{html} with an HTML table")


def cmd_load(work: Path, apply: bool, batch_size: int) -> None:
    from psycopg.types.json import Jsonb

    from app.db import get_pool
    from worker.queue import enqueue
    m = load_manifest(work)
    stamp = m["stamp"]
    hashes = [p.stem for p in (work / "texts").glob("*.json")]
    with get_pool().connection() as conn:
        rows = conn.execute(
            """SELECT d.id, d.content_hash, t.parse_backend, t.parse_model
               FROM documents d LEFT JOIN document_texts t ON t.document_id = d.id
               WHERE d.status <> 'withdrawn' AND d.content_hash = ANY(%s)""",
            (hashes,)).fetchall()
    todo = [(doc_id, h) for doc_id, h, b, mod in rows if (b, mod) != ("sonnet", stamp)]
    print(f"{len(rows)} target documents match by content_hash; {len(todo)} to load "
          f"({len(rows) - len(todo)} already carry {stamp})")
    if not apply:
        print("dry run: nothing written. Re-run with --apply.")
        return
    for i in range(0, len(todo), batch_size):
        group = todo[i:i + batch_size]
        with get_pool().connection() as conn:
            with conn.transaction():
                for doc_id, h in group:
                    t = json.loads((work / "texts" / f"{h}.json").read_text())
                    conn.execute(
                        """INSERT INTO document_texts
                               (document_id, full_text, page_boundaries, char_count,
                                parsed_content_hash, parse_backend, parse_model)
                           VALUES (%s, %s, %s, %s, %s, 'sonnet', %s)
                           ON CONFLICT (document_id) DO UPDATE
                           SET full_text = EXCLUDED.full_text,
                               page_boundaries = EXCLUDED.page_boundaries,
                               char_count = EXCLUDED.char_count,
                               parsed_content_hash = EXCLUDED.parsed_content_hash,
                               parse_backend = EXCLUDED.parse_backend,
                               parse_model = EXCLUDED.parse_model""",
                        (doc_id, t["full_text"], Jsonb(t["page_boundaries"]),
                         len(t["full_text"]), h, stamp))
                    enqueue(conn, doc_id)
        # Wait for the group before loading the next. Between this write and the
        # document's embed stage, its chunks still come from the old text, so
        # keep that window to one group's worth of documents.
        ids = [g[0] for g in group]
        while True:
            with get_pool().connection() as conn:
                still_open = conn.execute(
                    """SELECT count(*) FROM ingestion_jobs
                       WHERE document_id = ANY(%s) AND status IN ('queued','running')""",
                    (ids,)).fetchone()[0]
            if not still_open:
                break
            print(f"group {i // batch_size + 1}: {still_open} jobs open; waiting 30s", flush=True)
            time.sleep(30)
        print(f"loaded {min(i + batch_size, len(todo))}/{len(todo)}", flush=True)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("work")
    p.add_argument("--bucket", required=True)
    p.add_argument("--ids-file")
    for name in ("submit", "retry"):
        p = sub.add_parser(name)
        p.add_argument("work")
        p.add_argument("--budget-usd", type=float, required=True)
    for name in ("fetch", "assemble"):
        sub.add_parser(name).add_argument("work")
    p = sub.add_parser("load")
    p.add_argument("work")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--batch-size", type=int, default=20)
    a = ap.parse_args(argv)
    work = Path(a.work).expanduser()
    {"plan": lambda: cmd_plan(work, a.bucket, a.ids_file),
     "submit": lambda: cmd_submit(work, a.budget_usd),
     "retry": lambda: cmd_retry(work, a.budget_usd),
     "fetch": lambda: cmd_fetch(work),
     "assemble": lambda: cmd_assemble(work),
     "load": lambda: cmd_load(work, a.apply, a.batch_size)}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run the tests.** Run `PY -m pytest tests/test_batch_parse_script.py -v`. Expected: PASS.

- [ ] **Step 5: Add a DB-backed load test** to `tests/test_worker_stages.py`, in the parse-cache class, reusing `_seed`, `_forbid_parse` and `_stamps`:
  - Seed a document with Mistral text.
  - Write a WORK dir: a `manifest.json` with the current `policy.fingerprint()` and stamp `claude-sonnet-5-5+<POLICY_VERSION>`, plus `texts/abc123.json`.
  - Point `scripts.batch_parse.get_pool` at the scratch DB the way the other DB tests do, and stub the job-count wait to return 0.
  - Run `cmd_load(work, apply=True, batch_size=5)`. Assert the row now carries `('sonnet', 'claude-sonnet-5-5+<version>')` and the new text, and that a second run reports 0 to load.
  - Run the parse stage on that document with `_forbid_parse` installed. It must re-use the loaded text and keep the `sonnet` stamp.

  Run `PY -m pytest tests/test_worker_stages.py -v -k batch_parse`. Expected: PASS.

- [ ] **Step 6: Commit.** `git add search-service/scripts/batch_parse.py search-service/tests && git commit -m "feat(parse): one-time Batch API rebuild writing re-usable document_texts rows"`

### Task 11: Quality gate through the production code (≈$5–10)

**Files:** Create `evaluation/parser-eval/run_adapter.py`; Modify `evaluation/parser-eval/README.md`

- [ ] **Step 1: Create `run_adapter.py`:**

```python
"""Run the PRODUCTION parse policy over a parser-eval page set.

Unlike run_openrouter.py (which reproduces the evaluation), this imports
search-service/worker/parsing, so prompt, budget, effort, routing pin,
normalization and validation are exactly what the worker sends. Outputs land
where score_text_layer.py and score_v2_method.py read them.

Usage (repo root, search-service venv):
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> \
      [--transport openrouter|anthropic] [--limit N]

Keys, never printed or written to output:
  openrouter  OPENROUTER_API_KEY if set, else the login-Keychain item
              run_openrouter.py stores (account askwri-parser-eval,
              service openrouter-api-key)
  anthropic   the SDK's own resolution: ANTHROPIC_API_KEY or an
              `ant auth login` profile. Same params as scripts/batch_parse.py,
              sent synchronously, so the gate measures what the batch produces.
Prints the page count and an estimate before calling anything; --limit caps
the pages sent.
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "search-service"))
from pydantic import SecretStr  # noqa: E402

from app.config import get_settings  # noqa: E402
from worker.parsing import openrouter, policy  # noqa: E402
from worker.parsing.pages import split_pages  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("set_dir", type=pathlib.Path)
ap.add_argument("--transport", choices=["openrouter", "anthropic"], default="openrouter")
ap.add_argument("--limit", type=int)
a = ap.parse_args()
SET = a.set_dir
manifest = json.loads((SET / "manifest.json").read_text())
out = SET / "adapter" / f"sonnet-{policy.POLICY_VERSION}-{a.transport}"
out.mkdir(parents=True, exist_ok=True)
settings = get_settings()

if a.transport == "openrouter":
    key = os.environ.get("OPENROUTER_API_KEY") or subprocess.run(
        ["security", "find-generic-password", "-a", "askwri-parser-eval", "-s", "openrouter-api-key", "-w"],
        capture_output=True, text=True).stdout.strip()
    if not key:
        sys.exit("No OpenRouter key (OPENROUTER_API_KEY or the Keychain item); nothing sent.")
    settings = settings.model_copy(update={"openrouter_api_key": SecretStr(key)})
else:
    import anthropic
    client = anthropic.Anthropic()


def parse_anthropic(page) -> tuple[str, dict]:
    msg = client.messages.create(**policy.anthropic_params(settings.parse_model, page.pdf))
    finish = {"end_turn": "stop", "max_tokens": "length"}.get(msg.stop_reason, msg.stop_reason)
    text = policy.normalize("".join(c.text for c in msg.content if c.type == "text"))
    problem = policy.page_problem(text, finish, page.layer_chars)
    if problem:
        raise RuntimeError(f"page {page.number}: {problem}")
    return text, {"input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens}


def one(ident: str) -> dict:
    page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
    row = {"id": ident, "transport": a.transport, "policy": policy.POLICY_VERSION,
           "fingerprint": policy.fingerprint()}
    t = time.monotonic()
    try:
        if a.transport == "openrouter":
            text, cost = openrouter.parse_page(settings, page)
            row["cost"] = cost
        else:
            text, usage = parse_anthropic(page)
            row.update(usage)
        (out / f"{ident}.md").write_text(text)
        row.update(status="ok", chars=len(text), html_table=policy.has_html_table(text))
    except Exception as e:  # noqa: BLE001: record and continue; scoring shows the gap
        row.update(status="error", error=type(e).__name__, detail=str(e)[:300])
    row["seconds"] = round(time.monotonic() - t, 2)
    print(ident, row["status"], row.get("chars"), flush=True)
    return row


idents = [f"{d['id']}--p{p}" for d in manifest["documents"] for p in d["selected_pdf_pages"]]
idents = idents[:a.limit] if a.limit else idents
print(f"{len(idents)} pages, about ${len(idents) * 0.023:.2f} at the dense-page rate", flush=True)
with ThreadPoolExecutor(4) as pool:
    rows = list(pool.map(one, idents))
(out / "results.json").write_text(json.dumps(rows, indent=2))
print("DONE", out, "cost $%.2f" % sum(r.get("cost", 0) for r in rows))
```

- [ ] **Step 2: Add the README row.** Add step `4c | run_adapter.py <set_dir> [--transport openrouter|anthropic] | The production policy (search-service/worker/parsing) over a page set, through either transport; outputs under <set>/adapter/sonnet-<version>-<transport>/, scored by steps 5 and 5b with that folder`.

- [ ] **Step 3: Run the gate in stages on the user's personal keys.** Ask for the user's go-ahead before each stage. The WRI-account run that research §7.4 says is still owed moves to Part 3, once the WRI key exists.
  1. **The 8 reference pages, both transports** (about $0.20 OpenRouter, $0.10 Anthropic). Stop here if any row errors, or if the provider and served-model checks reject the OpenRouter responses. The exact-match `model` and `provider` values OpenRouter returns are confirmed here: if Chat Completions echoes a dated route, widen the check to that exact string (Task 6 note).
  2. **The 27 hard pages, OpenRouter** (about $0.60).
  3. **The 100 ordinary pages, OpenRouter** (about $2).

  Then score:
  - `score_text_layer.py SET SET/adapter/sonnet-p1-openrouter` for the hard and ordinary sets;
  - `score_v2_method.py <recovery-v2> out.json p1or=REFSET/adapter/sonnet-p1-openrouter p1an=REFSET/adapter/sonnet-p1-anthropic` for the reference set. Its control candidates must reproduce the published numbers first.
  - `score_text_layer.py REFSET REFSET/adapter/sonnet-p1-openrouter REFSET/adapter/sonnet-p1-anthropic` for transport parity on numbers.

| Measure | Bar |
|---|---|
| Reference prose edits / 5,600 chars | ≤ 2 |
| Reference cells / 96 | **96** (was 80 via OpenRouter) |
| Ordinary-100 numbers kept | ≥ 99.8% |
| Hard-27 numbers kept | ≥ 99.8% |
| Outputs with HTML tables, wrapping fences or preamble | 0 |
| `status == "error"` | 0. A FatalParseError naming the provider or the served model means the routing pin or the exact-match check needs attention; stop and report it, and do not loosen the pin |
| $ per 1,000 ordinary pages | recorded (expect ≤ $18.52) |
| **Transport parity** (reference pages, Anthropic vs OpenRouter) | cells equal; prose edits within 2; numbers kept within 0.5 pt; median output tokens within 15%. If parity fails, compare `usage`: OpenRouter's `reasoning.effort` mapping may differ from `output_config.effort`. Fix `policy.openrouter_body` under test **before any batch spend**. |

- [ ] **Step 4: Iterate if needed.** If a bar fails because of the format rules, edit `FORMAT_RULES`, bump to `p2`, re-pin the fingerprint, and repeat. Record the result in `docs/research/2026-12-0X-sonnet-policy-gate.md`.

- [ ] **Step 5: Commit.** `git add evaluation/parser-eval docs/research && git commit -m "eval(parser): production-policy gate for Sonnet p1"`

### Task 12: Docs

- [ ] **Step 1: Rewrite the stale passages** (rewrite in place; the history stays in the dated docs):
  - `docs/model-inventory-and-migration.md`: add the parser row (`parse_model` / `parse_openrouter_model`, `claude-sonnet-5-5`, effort `high`, OpenRouter pinned to Anthropic, policy `p1`). Replace "OCR `mistral-ocr-latest`". Correct the claim that OCR is priced in `usage_meter.py` (it never was; the worker logs OpenRouter's billed cost per document).
  - `docs/document-management.md`:
    - The parse row (line 250): backends `pypdf`/`sonnet`; the per-page policy; the **re-use rule and `--reparse`**; original stamps kept; `mistral` rows as data; blank rule; fail-the-document; no document-size cap.
    - Delete the transport, shrink and split paragraphs. Replace the `batch_ocr.py` section (around line 330) with `batch_parse.py`: what it does, that its rows carry the worker's stamp and are re-used on re-ingest, and its plan → submit → fetch → retry → assemble → load steps.
    - Fix line 63 (writers) and line 714 (stamps).
  - `docs/runbooks/pdf-parser-migration.md` §1: `sonnet` is integrated, Mistral is removed, and re-parsing is per document through `--reparse`.
  - `docs/runbooks/secret-rotation.md`: `MISTRAL_API_KEY` → `OPENROUTER_API_KEY` in the worker's key list. Validation is `https://openrouter.ai/api/v1/key`, status only.
  - `docs/runbooks/qa-push-deploy.md` lines 205–245: the cache section describes the re-use rule.
  - `docs/runbooks/production-release.md` (Secrets Manager item): key names.
  - `CLAUDE.md` Env vars: `PARSE_BACKEND` (`pypdf`|`sonnet`) and `OPENROUTER_API_KEY` (worker); the model lives in `search-service/app/config.py`; `reingest_all --reparse` for deliberate re-parses.

- [ ] **Step 2: Check for leftovers.** Run `git grep -n -i "mistral" -- docs/runbooks docs/document-management.md docs/model-inventory-and-migration.md CLAUDE.md .env.example`. Expected: only historical, past-tense references and the `mistral`-rows-as-data note.

- [ ] **Step 3: Commit.** `git add -A docs CLAUDE.md && git commit -m "docs: Sonnet parser for new documents; deliberate re-parse; Mistral removed"`

### Task 13: Verify and open the PR

- [ ] **Step 1: Run the full suites.** `cd search-service && PY -m pytest tests/ -q`, then `cd .. && npm test -- --silent && npm run lint && npm run format:check`. Expected: all PASS. Report any failure with its output.
- [ ] **Step 2: Open the PR to `qa`** (never `main`). The body links this plan, the Part 1 findings, and the Task 11 gate result. It states:
  - Merging deploys qa, whose worker is at 0.
  - **Before qa's worker is ever scaled up**, the qa `INGESTION_WORKER_ENV` secret must drop `MISTRAL_API_KEY` and set a valid `PARSE_BACKEND` (Part 3, Task 16 Step 1). Otherwise the worker refuses to start.
- [ ] **Step 3: Merge only after the Task 11 gate passes.** If the gate bumps the policy, that commit lands in this PR.

---

## Part 3 — Re-parse the corpus once, validate on QA, then production

Run from the main checkout on `qa` after the merge, with `search-service/venv`.

- The user runs every command that uses their Anthropic key, in their own terminal.
- `WORK` is a durable directory outside the repo, e.g. `~/askwri-parse-rebuild-2026-12/`. It holds the PDFs and the text archive; back it up. Batch results are kept by Anthropic for 29 days; the archive in `WORK` is ours indefinitely.
- Production's bucket is `askwri-data` (read from the task definition 2026-12-01).

### Task 14: Plan and canary the batch

- [ ] **Step 1: Plan the full run** (read-only DB; S3 GETs):

```bash
./scripts/with-remote-env.sh production bash -c \
  'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/askwri-parse-rebuild-2026-12 --bucket askwri-data'
```

  Expected:
  - about 619 documents;
  - about 30,000 pages to send, minus blank pages;
  - an estimate near $350, the high side;
  - a `skipped` list in `manifest.json`. Explain every entry before going on.

- [ ] **Step 2: Set a cap.** The user sets a workspace spend limit on their Anthropic account at about 1.25× the estimate.

- [ ] **Step 3: Canary with 4 documents in their own WORK.** Write the UUIDs of 4 short production documents (en, zh, es, pt; one with a table and one with a chart) to `~/canary-ids.txt`. Then:

```bash
./scripts/with-remote-env.sh production bash -c \
  'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/askwri-canary --bucket askwri-data --ids-file ~/canary-ids.txt'
cd search-service
./venv/bin/python -m scripts.batch_parse submit ~/askwri-canary --budget-usd 5
./venv/bin/python -m scripts.batch_parse fetch ~/askwri-canary
./venv/bin/python -m scripts.batch_parse assemble ~/askwri-canary
```

  Expected: 4 assembled, 0 incomplete, and the real spend printed. Read each `texts/*.json` against its PDF, especially the chart pages Mistral had replaced with placeholders.

### Task 15: Full batch

- [ ] **Step 1: Submit.** Run `submit ~/askwri-parse-rebuild-2026-12 --budget-usd <estimate × 1.1>`. Expected: 1–2 batches of up to 200 MB each, with their ids printed.
- [ ] **Step 2: Fetch and retry.** Run `fetch`; it polls and usually finishes within an hour, 24 h at most. Then run `retry --budget-usd 20` and `fetch` until `retry` reports 0 pages, or the same pages keep failing (usually refusals or truncation).
- [ ] **Step 3: Assemble.** Run `assemble`. Expected: nearly all documents assembled. `incomplete.json` lists the rest with page-level reasons.
  - Those documents keep their Mistral text for now.
  - After the production release, they are re-parsed through the worker: `reingest_all --ids … --reparse`, Task 18 Step 5.
  - Record the counts and the real spend in the migration record (`docs/runbooks/pdf-parser-migration.md` §12).

### Task 16: Validate on QA

- [ ] **Step 1: Interim qa worker configuration (user).** There is no WRI OpenRouter key yet, and the personal key never goes in a secret.
  - Rebuild the qa `INGESTION_WORKER_ENV` secret by allowlist (`docs/runbooks/secret-rotation.md`): `PARSE_BACKEND=pypdf`, minus `MISTRAL_API_KEY`.
  - This is safe for this run because only loaded documents are enqueued, and every one of them re-uses its Sonnet text. pypdf never parses anything here.
  - Redeploy qa with `gh workflow run deploy-qa.yml --ref qa`, and verify the running image is the merged SHA.
- [ ] **Step 2: Make qa a copy of production.**
  - Confirm no qa-only work would be lost: `./scripts/sync-corpus.sh qa production` (dry run). Expected: 0 documents to copy. If not 0, stop and resolve with the user.
  - Then run `./scripts/clone-corpus.sh production qa` (it TRUNCATEs qa's corpus tables; `ingestion_jobs` is not cloned), then `./scripts/fingerprint-corpus.sh production qa`. Expected: parity.
- [ ] **Step 3: Rebuild search state and take a Mistral baseline.**
  - Rebuild sparse statistics and reindex per `docs/runbooks/qa-push-deploy.md`.
  - Run `npm run eval:qa` and save the output under `evaluation/baselines/2026-12-XX-qa-mistral-prod-clone*`.
  - Capture cite scores with `search-service/scripts/capture_cite_scores.py`.
- [ ] **Step 4: Check for open qa jobs** before the worker starts: `./scripts/with-remote-env.sh qa psql -c "select status, count(*) from ingestion_jobs where status in ('queued','running') group by 1"`. Expected: none. Otherwise, resolve them first, because they would run under pypdf.
- [ ] **Step 5: Scale up and load.**
  - Scale up: `aws ecs update-service --region us-east-2 --cluster askwri-app-qa-cluster --service askwri-app-qa-ingestion-worker --desired-count 1`. Logs show `Ingestion worker started`.
  - Dry run: `./scripts/with-remote-env.sh qa bash -c 'cd search-service && ./venv/bin/python -m scripts.batch_parse load ~/askwri-parse-rebuild-2026-12'`. Expected: about 619 targets.
  - Repeat with `--apply`. It loads 20 documents, waits for their jobs, and moves on.
- [ ] **Step 6: Prove the corpus was parsed once.**
  - Every loaded document logs `parse cache hit (sonnet)`, and no log line shows a parse.
  - `SELECT parse_backend, parse_model, count(*) FROM document_texts GROUP BY 1,2` shows `sonnet | claude-sonnet-5-5+p1` for all but the incomplete documents, which stay `mistral`.
  - Then scale the qa worker back to 0.
- [ ] **Step 7: Acceptance.**
  - Rebuild sparse statistics and reindex. `SPARSE_EN_HANDLES=true` must match qa.tfvars.
  - Run `npm run eval:qa` against the Step 3 baseline, plus the cite eval.
  - Re-derive `cite_logit_floor` with `capture_cite_scores.py` and `analyze_cite_scores.py`.
  - Spot-check 2 documents per language against their source pages: chart values present, citations on the right page.
  - Confirm `human` and `external` metadata and tags are untouched.
  - Record everything in `docs/research/2026-12-XX-sonnet-rebuild-qa-acceptance.md`.
- [ ] **Step 8: Ship the new cite floor.** If it moved, change it in `search-service/app/config.py` in a small PR to `qa`, with the derivation numbers in the comment. It ships with the production release.

### Task 17: Production release (needs the WRI OpenRouter key)

- [ ] **Step 1: Read the release runbook** (`docs/runbooks/production-release.md`) start to finish and follow it. **Do not mirror qa data for this release**; Task 18 changes production's data.
- [ ] **Step 2: Update the production secret (user).** Before the worker rolls, update `--env production` `INGESTION_WORKER_ENV`: `PARSE_BACKEND=sonnet`, plus `OPENROUTER_API_KEY` (the WRI key, validated status-only against `https://openrouter.ai/api/v1/key`), minus `MISTRAL_API_KEY`. Without it the new worker refuses to start, and ingestion stops.
  - Production's worker also still carries a `WORKER_LLM_MODEL` env var (seen 2026-12-01), which `docs/model-inventory-and-migration.md` says was retired. Drop it in the same secret rebuild if it is in the secret; if Terraform injects it, raise it as a separate finding.
- [ ] **Step 3: First run on WRI's OpenRouter account.** After the release, the first new production upload is the canary.
  - Check that it reaches `done` with `parse_backend='sonnet'`, its log shows `sonnet parse: … billed $…`, and its citations land on the right page.
  - Set a credit limit on the WRI key at the agreed monthly budget.

### Task 18: Load production

- [ ] **Step 1: Take the recovery point.** `aws rds create-db-snapshot --region us-east-2 --db-instance-identifier askwri-db1 --db-snapshot-identifier askwri-db1-pre-sonnet-load-2026-12-XX`. Wait for `available`, and record the id.
- [ ] **Step 2: Dry-run, then load.** Run `load` through `with-remote-env.sh production`, in a low-traffic window, then repeat with `--apply`. Each group's documents leave search while they process and are restored to their prior status at publish (#310).
- [ ] **Step 3: Prove no parser calls.** Production's logs show `parse cache hit (sonnet)` for every loaded document. The WRI OpenRouter key's usage does not move during the load.
- [ ] **Step 4: Rebuild search state.** Run the sparse rebuild and reindex. Then run `./scripts/fingerprint-corpus.sh qa production`. Expected: texts match for every document both hold. Explain any document production has that qa lacks (uploads since the clone).
- [ ] **Step 5: Catch up the stragglers through the worker** (OpenRouter, WRI key). These are documents uploaded after Task 14's plan (still `mistral`) plus `incomplete.json`. List them with `SELECT d.id FROM documents d JOIN document_texts t ON t.document_id = d.id WHERE d.status <> 'withdrawn' AND t.parse_backend = 'mistral'`, then run `reingest_all --ids … --reparse` through `with-remote-env.sh production`. Expected afterwards: 0 `mistral` rows, or each remaining one explained (a page that still fails lands in review naming the page).
- [ ] **Step 6: Check production.** Use the runbook's production checks, and spot-check citations on 4 documents (en, zh, es, pt).

### Task 19: Close out

- [ ] **Step 1: Point qa at Sonnet properly.** Once the WRI key exists, set qa's worker secret to `PARSE_BACKEND=sonnet` plus `OPENROUTER_API_KEY`, so qa matches production.
- [ ] **Step 2: Revoke the Mistral key** after production has been verified.
- [ ] **Step 3: Delete the PDF copies.** Remove the copies in `WORK` and `~/askwri-pdfs` after the next production release confirms nothing needs them. Keep `WORK/texts/` as the rebuild's record.
- [ ] **Step 4: Update the migration record** (`docs/runbooks/pdf-parser-migration.md` §12): Batch and OpenRouter spend, counts, incomplete documents and their outcomes.

---

## Self-review notes

- **Spec coverage:**
  - Measure first: Tasks 1–2 (done).
  - Sonnet via OpenRouter for new documents: Tasks 3–7.
  - Re-use stored text, with no surprise re-parse: Tasks 7–8.
  - Model settings in one place: Task 3 and the Task 9 pin test.
  - Key storage: Tasks 16, 17 and 19, plus the docs.
  - Mistral removed: Tasks 7 and 9.
  - Quality and consistency: Task 4 (format rules, routing pin, both transports from one policy), Task 6 (served-model check), Task 11 (gate and transport parity).
  - Cost levers: Task 4 (format rules, version guard), Task 5 (blank skip), Task 6 (page retry, fast stop), Task 14 (spend cap), Task 17 (OpenRouter credit limit), and Batch for the rebuild.
  - Parse once: Tasks 16 Step 6 and 18 Step 3 prove it.
  - QA first: Task 16, before the release in Task 17.
- **Judgement calls for review:**
  - Zero data retention not required (user decision); adding it later is a policy bump.
  - The personal OpenRouter key is used for local gate stages only; the user's Anthropic key for the gate's Anthropic arm and the batch. No personal key ever enters a secret.
  - qa runs `PARSE_BACKEND=pypdf` only during Task 16, while the WRI key doesn't exist. It never parses, because only loaded documents are enqueued.
  - Mistral text is re-used for documents the batch could not complete until Task 18 Step 5 re-parses them.
  - pypdf text is never re-used under `sonnet`; text from any model parser is.
