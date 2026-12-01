# Sonnet 5.5 parser for new documents, and a measurement of the Mistral corpus — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** (1) Measure, at no API cost, how much the Mistral-parsed production corpus lost, document by document. (2) Ship Claude Sonnet 5.5, through OpenRouter, as the parser for new and changed documents, while existing text is re-used until someone deliberately re-parses it. Whether to re-parse old documents, and which ones, is decided afterwards from (1).

**Architecture:**
- **Part 1** is one read-only evaluation script. It scores each production document's stored Mistral text against its PDF's own text layer, then reports loss per document, language and status, with the re-parse cost at several thresholds.
- **Part 2** adds a `worker/parsing/` package: one parse policy (prompt, budget, effort, routing pin, page split, blank rule, validation), a per-page OpenRouter client, and a page-parallel document parser. Mistral OCR and its Ghostscript shrink/split are removed.
- **The parse cache changes from "re-parse whenever the parser changes" to "re-use text from these exact bytes until someone re-parses on purpose"**, with the original stamps preserved. A targeted re-parse becomes `reingest_all --ids … --reparse`.

**Tech Stack:** Python 3.12, `requests`, `pypdf`, `pypdfium2` (eval only), psycopg 3, boto3 (eval read-only), pytest.

---

## 0. Decisions, facts, scope

### Decisions (2026-12-01)

| Decision | Choice |
|---|---|
| Existing documents | **Not re-parsed now.** Their Mistral text is re-used. Part 1 measures the damage; a full or targeted re-parse is a separate decision taken on that evidence. |
| New and changed documents | Sonnet 5.5 through OpenRouter (WRI org key), pinned to Anthropic. |
| Re-parse trigger | **Only deliberate:** `reingest_all --ids … --reparse`, or `FORCE_REPARSE=true` on the worker. A routine re-ingest, a parser-model change or a policy-version bump never re-parses on its own, so a tagging or prompt campaign can't silently re-parse the corpus at about $600. |
| Mistral removal | Same PR. Existing Mistral rows remain as data, with their `mistral` stamps intact. |
| Key storage | `OPENROUTER_API_KEY` goes in the `INGESTION_WORKER_ENV` GitHub secret (qa repo-level, production env-scoped), per `docs/runbooks/secret-rotation.md`. The user does the secret write. Secrets Manager stays separate. |
| Prompt | The evaluated prompt verbatim plus format rules, passed through the Part 2 quality gate before shipping. |
| Routing | `provider: {only: ["anthropic"], allow_fallbacks: false, data_collection: "deny"}`. The consistency guarantee is unchanged: Anthropic's endpoint or nothing, and no host that trains on the data. **Zero data retention is not required** (user, 2026-12-01). Anthropic's own retention policy applies, and the corpus is published WRI material. |
| Keys until WRI's exists | There is no WRI OpenRouter key yet. **Local tests use the user's personal key, small runs only**: the quality gate is staged (8 → 27 → 100 pages, about $3 total) and needs the user's go-ahead per stage. The personal key is read from the login Keychain item the parser evaluation already uses (account `askwri-parser-eval`, service `openrouter-api-key`), and is **never** put in `.env*`, a GitHub secret or a deployed environment. Deploying anywhere (Task 13 Steps 3–4) is blocked until the WRI key exists. |
| Page failure | Fails the document, naming the page. Nothing partial is stored. |
| Cost levers kept | Format rules (fewer output tokens); skip blank pages; retry a page rather than the document, and stop fast when an error cannot recover; a spend cap on the WRI OpenRouter key; the policy-version guard. |
| Dropped from the earlier plan | The Anthropic Batch rebuild, its archive and load tooling, and the `anthropic` SDK. If Part 1 calls for a full rebuild, the default is the worker on OpenRouter (`--reparse` in batches). Batch is revisited only if its roughly $300 saving matters. |

### Measured facts relied on

- **Production (read-only, 2026-12-01):** 619 non-withdrawn documents, all `mistral` (614 `mistral-ocr-latest`, 5 `+gs300`), about 30,680 pages; 279 `searchable`, 340 `needs_review`.
- **Research 2026-11-26 §7:**
  - Mistral keeps 85.5% of numbers on ordinary pages and 77.1% over the 24 hard documents. Losses concentrate on chart pages, which come back as an `![img-N.jpeg]` placeholder, and on decimal-point drops.
  - Sonnet keeps 99.9% on ordinary pages and 99.8% on hard pages, with 96/96 reference cells via Claude Code but 80/96 via OpenRouter (one figure written as a flat list).
  - OpenRouter billed $18.52 per 1,000 ordinary pages and $23 per 1,000 dense pages.
- **Sonnet 5.5 API:** `claude-sonnet-5-5`. Omitting `thinking` runs adaptive thinking; `disabled` thinking and a non-default `temperature` are both a 400. Effort defaults to `high`. A request is capped at 32 MB.
- **Evaluated prompt** (`evaluation/results/parser-comparison-2026-11-24/recovery-v2/run-settings.json`, gitignored): verbatim in Task 4.

### Not in scope

Re-parsing existing documents (decided after Part 1). Secrets Manager. Retrieval tuning. The number-check guard. Self-hosting.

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
| `evaluation/parser-eval/run_adapter.py` | create | the production policy over an eval page set (quality gate) |
| tests: `test_parse_policy.py`, `test_parse_pages.py`, `test_parse_openrouter.py` | create | |
| tests: `test_parse_backend.py`, `test_worker_stages.py`, `test_worker_pipeline.py`, `test_settings_secrets.py`, `test_model_pins.py`, `test_reingest_all_script.py` | modify | |
| `src/app/api/admin/intake/route.ts`, `src/app/admin/upload/page.tsx` | modify | comments and help text only |
| docs (Task 13) | modify | |

`PY` below means the main checkout's search-service venv: `/Users/davidgutelius/dev/askwrimvp/search-service/venv/bin/python`. Run pytest from `search-service/`.

---

## Part 1 — Measure the stored Mistral corpus (no API calls, no writes)

Part 1 is independent of Part 2 and can run first or in parallel.

### Task 1: Per-document scorer for stored text

**Files:** Create `evaluation/parser-eval/score_stored_corpus.py`; Modify `evaluation/parser-eval/README.md`

Why a new script rather than `score_qa_text.py`:
- (a) That script covers only the hard set.
- (b) It builds pages only from stored text, so a page the parser dropped entirely is never scored.
- (c) With one candidate, `score_text_layer.py`'s "suspect" rule (best candidate under 80%) flags exactly the pages this measurement exists to find.

This script includes every page and aggregates from the raw per-page rows. It excludes only pages whose text layer is damaged, and reports suspect pages separately rather than dropping them.

- [ ] **Step 1: Create the script:**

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

- [ ] **Step 2: Smoke-run on 5 documents against qa**, which holds Mistral text for a subset. First set up the eval venv once: `python3 -m venv /tmp/parser-eval-venv && /tmp/parser-eval-venv/bin/pip install "psycopg[binary]" boto3 pypdf pypdfium2`. Read the qa worker's bucket name (non-secret) from its task definition:

```bash
aws ecs describe-task-definition --region us-east-2 --task-definition askwri-app-qa-ingestion-worker \
  --query "taskDefinition.containerDefinitions[0].environment[?name=='DOCUMENTS_S3_BUCKET'].value" --output text
./scripts/with-remote-env.sh qa /tmp/parser-eval-venv/bin/python evaluation/parser-eval/score_stored_corpus.py \
  ~/askwri-pdfs ~/askwri-loss-qa-smoke --bucket <bucket> --limit 5
```

  Expected: 5 documents listed, then a `summary.md` printed with non-empty tables. Check one document by hand: open `documents.csv`, pick a page under 50% in `set/text-layer-scores.json`, and compare the PDF page with `set/stored/<page>.md`. The loss should be visible, typically a chart or table.

- [ ] **Step 3: Add the README row.** Under Workflow in `evaluation/parser-eval/README.md`, add step `0c | score_stored_corpus.py <pdf_dir> <out_dir> --bucket B [--limit N] | Per-document loss report for any environment's stored text: every page, including ones the parser dropped; suspect pages counted, not hidden. Read-only; run through scripts/with-remote-env.sh <env>`.

- [ ] **Step 4: Commit.** `git add evaluation/parser-eval && git commit -m "eval(parser): per-document loss report for stored corpus text"`

### Task 2: Run it on production and write it up

- [ ] **Step 1: Run against production** (read-only; the user has authorised read-only production access for this measurement). Use the production worker's bucket, read the same way with `askwri-app-production-ingestion-worker`.

```bash
./scripts/with-remote-env.sh production /tmp/parser-eval-venv/bin/python evaluation/parser-eval/score_stored_corpus.py \
  ~/askwri-pdfs ~/askwri-loss-production-2026-12 --bucket <bucket>
```

  Expected: about 619 documents and about 30,700 pages. It takes tens of minutes, mostly S3 download and page rendering.

- [ ] **Step 2: Check the suspect and worst pages by eye.** Take the 10 worst documents and every document with suspect pages. For 2 pages each, compare the rendered page, the text layer and the stored text. Record whether the loss is real (chart placeholder, dropped decimal, missing table) or hidden text in the layer.

- [ ] **Step 3: Write up the findings.** Write `docs/research/2026-12-0X-mistral-corpus-loss.md`:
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

## Part 2 — Sonnet for new and changed documents (one PR to `qa`)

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

- [ ] **Step 4: Create the package marker.** Create `worker/parsing/__init__.py` containing `"""Sonnet page parser: one policy (policy.py), one transport (openrouter.py)."""`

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

  The served-model check is an exact match. If the Task 12 canary shows that Chat Completions echoes a dated variant of the route, widen the check to that exact string, never to a prefix.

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
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> [--limit N]

Key: OPENROUTER_API_KEY if set, else the login-Keychain item run_openrouter.py
stores (account askwri-parser-eval, service openrouter-api-key). It is read
with `security`, never printed or written to output. Prints the page count and
an estimate before calling anything; --limit caps the pages sent.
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
ap.add_argument("--limit", type=int)
a = ap.parse_args()
SET = a.set_dir
manifest = json.loads((SET / "manifest.json").read_text())
out = SET / "adapter" / f"sonnet-{policy.POLICY_VERSION}"
out.mkdir(parents=True, exist_ok=True)

key = os.environ.get("OPENROUTER_API_KEY") or subprocess.run(
    ["security", "find-generic-password", "-a", "askwri-parser-eval", "-s", "openrouter-api-key", "-w"],
    capture_output=True, text=True).stdout.strip()
if not key:
    sys.exit("No OpenRouter key (OPENROUTER_API_KEY or the Keychain item); nothing sent.")
settings = get_settings().model_copy(update={"openrouter_api_key": SecretStr(key)})


def one(ident: str) -> dict:
    page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
    row = {"id": ident, "policy": policy.POLICY_VERSION, "fingerprint": policy.fingerprint()}
    t = time.monotonic()
    try:
        text, cost = openrouter.parse_page(settings, page)
        (out / f"{ident}.md").write_text(text)
        row.update(status="ok", chars=len(text), cost=cost, html_table=policy.has_html_table(text))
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

- [ ] **Step 2: Add the README row.** Add step `4c | run_adapter.py <set_dir> | The production policy (search-service/worker/parsing) over a page set; outputs under <set>/adapter/sonnet-<version>/, scored by steps 5 and 5b with that folder`.

- [ ] **Step 3: Run the gate in stages on the user's personal key.** Ask for the user's go-ahead before each stage. The WRI-account run that research §7.4 says is still owed moves to Task 13 Step 3, once the WRI key exists.
  1. The 8 reference pages (about $0.20). Stop here if any row errors, or if the provider and served-model checks reject the responses. The exact-match `model` and `provider` values OpenRouter returns are confirmed here: if Chat Completions echoes a dated route, widen the check to that exact string (Task 6 note).
  2. The 27 hard pages (about $0.60).
  3. The 100 ordinary pages (about $2).

  Then score:
  - `score_text_layer.py SET SET/adapter/sonnet-p1` for the hard and ordinary sets;
  - `score_v2_method.py <recovery-v2> out.json p1=REFSET/adapter/sonnet-p1` for the reference set. Its control candidates must reproduce the published numbers first.

| Measure | Bar |
|---|---|
| Reference prose edits / 5,600 chars | ≤ 2 |
| Reference cells / 96 | **96** (was 80 via OpenRouter) |
| Ordinary-100 numbers kept | ≥ 99.8% |
| Hard-27 numbers kept | ≥ 99.8% |
| Outputs with HTML tables, wrapping fences or preamble | 0 |
| `status == "error"` | 0. A FatalParseError naming the provider or the served model means the routing pin or the exact-match check needs attention; stop and report it, and do not loosen the pin |
| $ per 1,000 ordinary pages | recorded (expect ≤ $18.52) |

- [ ] **Step 4: Iterate if needed.** If a bar fails because of the format rules, edit `FORMAT_RULES`, bump to `p2`, re-pin the fingerprint, and repeat. Record the result in `docs/research/2026-12-0X-sonnet-policy-gate.md`.

- [ ] **Step 5: Commit.** `git add evaluation/parser-eval docs/research && git commit -m "eval(parser): production-policy gate for Sonnet p1"`

### Task 12: Docs

- [ ] **Step 1: Rewrite the stale passages** (rewrite in place; the history stays in the dated docs):
  - `docs/model-inventory-and-migration.md`: add the parser row (`parse_model` / `parse_openrouter_model`, `claude-sonnet-5-5`, effort `high`, OpenRouter pinned to Anthropic, policy `p1`). Replace "OCR `mistral-ocr-latest`". Correct the claim that OCR is priced in `usage_meter.py` (it never was; the worker logs OpenRouter's billed cost per document).
  - `docs/document-management.md`:
    - The parse row (line 250): backends `pypdf`/`sonnet`; the per-page policy; the **re-use rule and `--reparse`**; original stamps kept; `mistral` rows as data; blank rule; fail-the-document; no document-size cap.
    - Delete the transport, shrink and split paragraphs and the `batch_ocr.py` section (around line 330).
    - Fix line 63 (writers) and line 714 (stamps).
  - `docs/runbooks/pdf-parser-migration.md` §1: `sonnet` is integrated, Mistral is removed, and re-parsing is per document through `--reparse`.
  - `docs/runbooks/secret-rotation.md`: `MISTRAL_API_KEY` → `OPENROUTER_API_KEY` in the worker's key list. Validation is `https://openrouter.ai/api/v1/key`, status only.
  - `docs/runbooks/qa-push-deploy.md` lines 205–245: the cache section describes the re-use rule.
  - `docs/runbooks/production-release.md` (Secrets Manager item): key names.
  - `CLAUDE.md` Env vars: `PARSE_BACKEND` (`pypdf`|`sonnet`) and `OPENROUTER_API_KEY` (worker); the model lives in `search-service/app/config.py`; `reingest_all --reparse` for deliberate re-parses.

- [ ] **Step 2: Check for leftovers.** Run `git grep -n -i "mistral" -- docs/runbooks docs/document-management.md docs/model-inventory-and-migration.md CLAUDE.md .env.example`. Expected: only historical, past-tense references and the `mistral`-rows-as-data note.

- [ ] **Step 3: Commit.** `git add -A docs CLAUDE.md && git commit -m "docs: Sonnet parser for new documents; deliberate re-parse; Mistral removed"`

### Task 13: Verify, PR, deploy

- [ ] **Step 1: Run the full suites.** `cd search-service && PY -m pytest tests/ -q`, then `cd .. && npm test -- --silent && npm run lint && npm run format:check`. Expected: all PASS. Report any failure with its output.
- [ ] **Step 2: Open the PR to `qa`** (never `main`). The body links this plan and the Task 11 gate result, and states:
  - merging deploys qa, whose worker is at 0;
  - **before qa's worker is ever scaled up**, the user rebuilds the qa `INGESTION_WORKER_ENV` secret by allowlist: `PARSE_BACKEND=sonnet`, plus `OPENROUTER_API_KEY`, minus `MISTRAL_API_KEY`. Otherwise the worker refuses to start.
- [ ] **Blocked until WRI's OpenRouter org key exists.** Steps 1–2 can proceed, and merging is safe because qa's worker is at 0. Steps 3–4 need the WRI key: the personal test key must never go into a GitHub secret.
- [ ] **Step 3: Canary on qa after merge, with the WRI key.** This is also the first run on WRI's OpenRouter account. The user does the secret write. Then:
  - Scale the qa worker to 1: `aws ecs update-service --region us-east-2 --cluster askwri-app-qa-cluster --service askwri-app-qa-ingestion-worker --desired-count 1`.
  - Upload 4 short new PDFs (en, zh, es, pt) through qa's admin upload.
  - Confirm each reaches `done`, has `document_texts.parse_backend='sonnet'`, its log shows `sonnet parse: … billed $…`, and its citations land on the right page.
  - Re-ingest one existing Mistral document **without** `--reparse`. Confirm the log shows `parse cache hit (mistral)` and the stamp is still `mistral`.
  - Scale back to 0.
- [ ] **Step 4: Production.** Follow `docs/runbooks/production-release.md` start to finish. In the same release, the user updates the `--env production` `INGESTION_WORKER_ENV` secret (`PARSE_BACKEND=sonnet`, plus `OPENROUTER_API_KEY`, minus `MISTRAL_API_KEY`) **before the worker rolls**, or ingestion stops. **Do not mirror qa data for this release**: it changes code only.
  - Afterwards, check the first new production upload the same way as the qa canary.
  - Set a credit limit on the WRI OpenRouter key equal to the agreed monthly budget.
- [ ] **Step 5: Revoke the Mistral key** after production has been verified.

---

## After Part 1 and Part 2: the re-parse decision (not planned here)

The user chooses from the Part 1 report. Every option runs through the shipped worker. No new tooling is needed:

```bash
# per batch of ids (UUIDs), smallest first; production; costs money
./scripts/with-remote-env.sh production bash -c \
  'cd search-service && ./venv/bin/python -m scripts.reingest_all --ids <id,id,...> --reparse'
```

After any large batch: rebuild sparse keyword statistics, reindex, re-derive `cite_logit_floor`, then refresh qa from production. Those steps get their own short plan once the scope is known.

## Self-review notes

- **Spec coverage:**
  - Measure first: Tasks 1–2.
  - Sonnet for new documents via OpenRouter: Tasks 3–7.
  - Leave Mistral text and re-use it, with no surprise re-parse: Task 7 (rule plus original stamps) and Task 8 (`--reparse`).
  - Model settings in one place: Task 3 and the Task 9 pin test.
  - Key storage: Task 13 and the docs.
  - Mistral removed: Tasks 7 and 9.
  - Quality and consistency: Task 4 (format rules, routing pin, validation), Task 6 (served-model check), Task 11 (gate).
  - Cost levers: Task 4 (format rules, version guard), Task 5 (blank skip), Task 6 (page retry, fast stop), Task 13 (spend cap).
- **Judgement calls for review:**
  - Zero data retention not required (user decision). Adding it later is a policy bump.
  - Personal key for local stages only; deployment waits for the WRI key.
  - Re-using Mistral text for a document whose bytes never change, until someone re-parses it deliberately.
  - Re-using pypdf text under `sonnet` is refused (it would be a quality regression); text from any model parser is re-used.
