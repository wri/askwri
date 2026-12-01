# Sonnet 5.5 parser (OpenRouter day to day, one-time Batch rebuild) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace Mistral OCR with Claude Sonnet 5.5 as the ingestion parser. New uploads go through OpenRouter; the existing production corpus is re-parsed once through the Anthropic Message Batches API. Both paths produce the same text under one cache identity.

**Architecture:** A new `worker/parsing/` package holds one **parse policy**: model, prompt, output budget, effort, page split, blank-page rule and validation. Two thin transports build their requests from it: the worker's per-page OpenRouter client, and `scripts/batch_parse.py` for the one-time Batch rebuild. The parse-cache stamp names the policy (`claude-sonnet-5-5+p1`), not the transport. So rows the batch script writes are cache hits for the worker, and the corpus is parsed exactly once. Mistral code and the Ghostscript shrink/split that existed only for Mistral's 50 MB cap are deleted in the same PR.

**Tech Stack:** Python 3.12, `requests` (OpenRouter), `anthropic` SDK (Batch script only), `pypdf` (page split), psycopg 3, pytest. The changes land in the existing `search-service/` worker.

---

## 0. Decisions, facts, and what this plan deliberately does not do

### Decisions recorded (2026-12-01)

| Decision | Choice |
|---|---|
| Mistral removal | **Same PR** as the Sonnet backend. No Mistral fallback afterwards. |
| Key storage | `OPENROUTER_API_KEY` goes into the `INGESTION_WORKER_ENV` GitHub secret (repo-level for qa, `production` env-scoped for prod), using the procedure in `docs/runbooks/secret-rotation.md`. The secret write is done by the user, never the agent. It must be a WRI org key. Secrets Manager migration stays a separate change. |
| Rebuild | **Parse once.** Production is the primary ingestion environment, and qa's worker runs at `desired_count = 0`. The existing production corpus is parsed once through the **Anthropic Batch API on the user's own Anthropic key** (one-time cost). The text is stored in a local archive, loaded into qa for validation, then loaded into production. Re-ingest in both environments is a parse-cache hit, with zero parser calls. |
| Day to day | OpenRouter, WRI org key, pinned to Anthropic. |
| Prompt | Start from the evaluated prompt verbatim, add format rules, and **re-evaluate through the production code** before any batch spend (Phase B). |
| Cost levers adopted | (1) Format rules that cut output tokens. (2) Skip truly blank pages. (3) Retry a failed page, not the whole document; stop fast on errors that cannot recover. (4) Manifest excludes withdrawn documents, duplicates and missing PDFs. (5) Hard spend caps. (6) The policy version changes only on purpose, guarded by a test. Plus Batch pricing for the rebuild. |
| Rejected levers | Anything that reduces consistency or quality: keeping Mistral text for "good" documents, routing pages to a cheaper model or to the text layer, copying finished chunks instead of re-running downstream, and refusal fallbacks to a different model. |
| Routing (consistency) | Every OpenRouter request carries `provider: {only: ["anthropic"], allow_fallbacks: false, data_collection: "deny", zdr: true}`. No other host or model ever serves a page; a request that cannot be served this way fails. **`zdr: true` is an open question for the user**: if WRI's account cannot route Sonnet to a ZDR endpoint, the Task 16 canary fails loudly, and dropping the flag is the user's call. |
| Page failure | A page that still fails after its attempts **fails the document**: the job errors and names the page. No mixed-quality text is stored. |

### Measured facts this plan relies on

- **Production corpus (read-only query, 2026-12-01):** 619 non-withdrawn documents, all Mistral-parsed (614 `mistral-ocr-latest`, 5 `+gs300`), about 30,680 pages. 279 are `searchable` and 340 `needs_review`; 5 are withdrawn.
- **Sonnet quality (2026-11-26 research, `docs/research/2026-11-26-pdf-parser-openrouter-and-self-hosting.md` §7):** 99.89% of numbers kept on 100 ordinary pages (Mistral 85.49%) and 99.8% on 27 hard pages. 96/96 reference cells through Claude Code but **80/96 through OpenRouter**: one Portuguese figure came back as a flat list.
- **Rates:** OpenRouter billed $18.52 per 1,000 ordinary pages and $23 per 1,000 dense pages. Sonnet 5.5 is $2/$10 per million tokens, and the Batch API halves it. Estimate for the rebuild: about $570–700 through OpenRouter, roughly $285–355 through Batch.
- **Sonnet 5.5 API facts (claude-api reference, cached 2026-11-03):** model `claude-sonnet-5-5`. Omitting `thinking` runs **adaptive thinking**; `{type:"disabled"}` is a 400. Non-default `temperature` is a 400. Effort defaults to `high`. PDF requests are capped at 32 MB. Batches allow at most 100,000 requests or 256 MB and keep results for 29 days. `fallbacks` is rejected on Batches.
- **Evaluated prompt** (`evaluation/results/parser-comparison-2026-11-24/recovery-v2/run-settings.json`, gitignored): reproduced verbatim in Task 2.
- The parser evaluation split documents with `pypdf.PdfWriter` one page at a time (`evaluation/parser-eval/build_set.py:51`), and this plan splits the same way.

### Not in scope

Secrets Manager migration. Retrieval tuning beyond the cite-floor re-derivation that every corpus change requires (`search-service/app/config.py` `cite_logit_floor` comment). The number-check guard (research §7.3: too loose to ship). Self-hosting. Page-level resume across job retries (a job retry re-pays that document's pages, about 2¢ each).

---

## File map

| Path | Action | Responsibility |
|---|---|---|
| `search-service/worker/parsing/__init__.py` | create | package marker |
| `search-service/worker/parsing/policy.py` | create | the parse policy: prompt, budget, effort, routing pin, normalization, page validation, request builders for both transports, policy fingerprint |
| `search-service/worker/parsing/pages.py` | create | split into single-page PDFs, text-layer size, blank-page rule, stitch to `(full_text, page_boundaries)` |
| `search-service/worker/parsing/openrouter.py` | create | one page through OpenRouter: retries, fatal-error classification, served-model/provider check |
| `search-service/worker/parsing/document.py` | create | whole document: bounded concurrency, fail-the-document, cost log, startup config check |
| `search-service/worker/stages/parse.py` | modify | dispatch `sonnet`; stamp `claude-sonnet-5-5+p1`; delete Mistral, shrink, split |
| `search-service/worker/main.py` | modify | refuse to start on a misconfigured parser |
| `search-service/app/config.py` | modify | `parse_backend` Literal, Sonnet settings, delete Mistral settings |
| `search-service/scripts/batch_parse.py` | create | one-time Batch rebuild: plan, submit, fetch, retry, assemble, load |
| `search-service/scripts/batch_ocr.py`, `tests/test_batch_ocr_script.py` | delete | Mistral batch path |
| `search-service/scripts/parse_fixture.py` | modify | drop the `mistral` mode |
| `search-service/requirements.in` (+ compiled `.txt`) | modify | add `anthropic` |
| `search-service/Dockerfile`, `tests/test_dockerfile_worker.py`, `.github/workflows/pr-check.yml` | modify | drop Ghostscript (only the shrink used it) |
| `evaluation/parser-eval/run_adapter.py` | create | run the PRODUCTION policy and transports over an eval page set |
| tests: `test_parse_policy.py`, `test_parse_pages.py`, `test_parse_openrouter.py`, `test_batch_parse_script.py` | create | |
| tests: `test_parse_backend.py`, `test_worker_stages.py`, `test_worker_pipeline.py`, `test_settings_secrets.py`, `test_model_pins.py` | modify | Mistral → Sonnet |
| `.env.example`, `src/app/api/admin/intake/route.ts`, `src/app/admin/upload/page.tsx` | modify | text/comments only; the 100 MB upload cap stays (app memory) |
| docs: `docs/document-management.md`, `docs/model-inventory-and-migration.md`, `docs/runbooks/pdf-parser-migration.md`, `docs/runbooks/secret-rotation.md`, `docs/runbooks/qa-push-deploy.md`, `docs/runbooks/production-release.md`, `CLAUDE.md`, `evaluation/parser-eval/README.md` | modify | |

All pytest commands run from `search-service/` with the main checkout's venv: `../../../../search-service/venv/bin/python -m pytest …` from the worktree, or `./venv/bin/python -m pytest …` from the main checkout. Below, `PY` means that interpreter.

---

## Phase A — Code (one PR to `qa`)

### Task 1: Settings

**Files:** Modify `search-service/app/config.py:216-231`; Test `search-service/tests/test_parse_backend.py`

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

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_backend.py -v`. Expected: FAIL. `Settings(parse_backend="mistral")` raises nothing, and `worker.parsing` does not exist.

- [ ] **Step 3: Replace the parse block in `app/config.py`** (lines 216–231, from `# PDF parse backend` through `force_reparse: bool = False`) with:

```python
    # PDF parse backend. "pypdf" = the PDF's text layer (code default: needs
    # no key, and stays the validation oracle). "sonnet" = Claude Sonnet 5.5
    # transcribing one page per request under worker/parsing/policy.py.
    # Selected per environment through the worker's env. Any other value fails
    # at startup: before 2026-12 an unknown value silently fell through to
    # pypdf.
    parse_backend: Literal["pypdf", "sonnet"] = "pypdf"
    # The parser model's canonical (Anthropic API) id. It is what the parse
    # cache stamps, as "<parse_model>+<POLICY_VERSION>", so the worker
    # (OpenRouter) and scripts/batch_parse.py (Anthropic Batch API) share one
    # cache identity. Changing it re-parses the corpus on the next re-ingest.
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
    # Parse cache escape hatch (issue #310 follow-up). The parse stage reuses a
    # stored document_texts row when its stamps match the document's
    # content_hash and the current backend/model. FORCE_REPARSE=true bypasses
    # the read path for a deliberate re-parse.
    force_reparse: bool = False
```

- [ ] **Step 4: Create `search-service/worker/parsing/__init__.py`** with one line: `"""Sonnet page parser: one policy, two transports (see policy.py)."""`

- [ ] **Step 5: Leave the tests failing for now.** `test_unknown_backend_is_rejected_at_startup` and `test_parse_backend_defaults_to_pypdf` pass now. The other tests depend on Tasks 2–6 and pass at Task 6 Step 4.

- [ ] **Step 6: Commit.**

```bash
git add search-service/app/config.py search-service/worker/parsing/__init__.py search-service/tests/test_parse_backend.py
git commit -m "feat(parse): validate PARSE_BACKEND and add Sonnet parser settings"
```

### Task 2: The parse policy

**Files:** Create `search-service/worker/parsing/policy.py`; Test `search-service/tests/test_parse_policy.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_policy.py`:

```python
"""The parse policy is the single source of what a page becomes.

Both transports must ask for the same thing, and a change to anything that
alters emitted text must come with a POLICY_VERSION bump. The cache stamp
carries the version, and an unbumped change would let old and new text share
one stamp.
"""
from worker.parsing import policy

# One entry per released policy version. When this test fails because you
# changed the policy: bump POLICY_VERSION, add the new fingerprint here, and
# expect a full re-parse at the next re-ingest of every document.
PINNED = {
    "p1": "REPLACE_WITH_STEP_4_OUTPUT",
}

PDF = b"%PDF-1.4 tiny"


def test_policy_fingerprint_is_pinned_for_this_version():
    assert policy.fingerprint() == PINNED[policy.POLICY_VERSION], (
        "The parse policy changed without a POLICY_VERSION bump."
    )


def test_both_transports_send_the_same_prompt_budget_and_effort():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    a = policy.anthropic_params("claude-sonnet-5-5", PDF)
    o_text = [p for p in o["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    a_text = [p for p in a["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    assert o_text == a_text == policy.PROMPT
    assert o["max_tokens"] == a["max_tokens"] == policy.MAX_TOKENS
    assert o["reasoning"] == {"effort": policy.EFFORT}
    assert a["output_config"] == {"effort": policy.EFFORT}
    # Neither transport sets temperature (a 400 on Sonnet 5.5) or thinking
    # (omitted = adaptive, the evaluated configuration).
    for req in (o, a):
        assert "temperature" not in req and "thinking" not in req


def test_openrouter_is_pinned_to_anthropic_with_native_pdf():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    assert o["provider"] == {"only": ["anthropic"], "allow_fallbacks": False,
                             "data_collection": "deny", "zdr": True}
    assert o["plugins"] == [{"id": "file-parser", "pdf": {"engine": "native"}}]


def test_the_document_precedes_the_instruction():
    a = policy.anthropic_params("claude-sonnet-5-5", PDF)
    assert [p["type"] for p in a["messages"][0]["content"]] == ["document", "text"]


def test_normalize_strips_only_a_wrapping_fence():
    assert policy.normalize("```markdown\n# T\n\nbody\n```") == "# T\n\nbody"
    inner = "# T\n\n```\ncode on the page\n```\n\nafter"
    assert policy.normalize(inner) == inner
    assert policy.normalize("  text \n") == "text"


def test_page_problem():
    assert policy.page_problem("ok", "stop", 5000) is None
    assert policy.page_problem("", "stop", 0) is None            # blank-ish page
    assert "did not finish" in policy.page_problem("half", "length", 900)
    assert "refusal" in policy.page_problem("", "refusal", 900)
    assert "empty output" in policy.page_problem("", "stop", 900)


def test_html_table_detection():
    assert policy.has_html_table("<TABLE><tr><td>1</td></tr></TABLE>")
    assert not policy.has_html_table("| a | b |\n|---|---|\n| 1 | 2 |")
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_policy.py -v`. Expected: FAIL with `ImportError: cannot import name 'policy'`.

- [ ] **Step 3: Create `worker/parsing/policy.py`:**

```python
"""The parse policy: what a PDF page is turned into, and how that is asked for.

Two transports use it. The ingestion worker calls OpenRouter page by page
(openrouter.py); the one-time rebuild calls the Anthropic Message Batches API
(scripts/batch_parse.py). Both build their requests HERE, so a page gets the
same model, prompt, output budget and effort whichever path parsed it. That is
what makes the rebuild's stored text a valid parse-cache hit for the worker:
the stamp names this policy, not the transport.

POLICY_VERSION is part of the cache stamp. Bump it whenever anything that
changes emitted text changes: the prompt, MAX_TOKENS, EFFORT, the page split
or blank rule (pages.py), or normalize(). tests/test_parse_policy.py pins a
fingerprint per version, so an unbumped change to the constants fails CI; a
change to normalize() or pages.py logic is not fingerprinted, so bump by hand.
Bumping makes every stored parse a cache miss (a full re-parse, about $300+
at production's size), so it is a decision, not a side effect.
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

# Added for production (Phase B measures them before any batch spend).
# Pipe tables keep one table format corpus-wide and cost fewer output tokens
# than HTML. The grouping rule targets the one defect Sonnet showed in the
# evaluation: a four-column Portuguese figure returned as a flat list (80/96
# reference cells).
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
EFFORT = "high"      # Sonnet 5.5's default, stated so both transports send it

# Every OpenRouter request is served by Anthropic's first-party endpoint or not
# at all: no other host, no fallback, no data collection, zero retention.
PROVIDER = {"only": ["anthropic"], "allow_fallbacks": False,
            "data_collection": "deny", "zdr": True}

# A page whose text layer holds at least this many characters must not come
# back empty. Only an EMPTY output fails: a ratio rule would trip on invisible
# text layers (research §3: one page hides a 15,700-character spreadsheet).
EMPTY_OUTPUT_MIN_LAYER_CHARS = 200

# The Messages API caps a request at 32 MB, and base64 inflates the bytes 1.37x.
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

    `finish` is the transport's finish reason mapped so that 'stop' means the
    model completed: 'length' is truncation, 'refusal' a safety decline.
    """
    if finish != "stop":
        return f"did not finish (finish={finish})"
    if not text and layer_chars >= EMPTY_OUTPUT_MIN_LAYER_CHARS:
        return f"empty output for a page whose text layer has {layer_chars} characters"
    return None


def _b64(pdf: bytes) -> str:
    return base64.b64encode(pdf).decode()


def openrouter_body(route: str, pdf: bytes) -> dict:
    """Chat Completions body for one page (OpenRouter)."""
    return {
        "model": route,
        "max_tokens": MAX_TOKENS,
        "reasoning": {"effort": EFFORT},
        "provider": PROVIDER,
        "plugins": [{"id": "file-parser", "pdf": {"engine": "native"}}],
        "usage": {"include": True},
        "messages": [{"role": "user", "content": [
            {"type": "file", "file": {"filename": "page.pdf",
                                      "file_data": "data:application/pdf;base64," + _b64(pdf)}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def anthropic_params(model: str, pdf: bytes) -> dict:
    """Messages API params for one page (Anthropic; used inside Batch requests)."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64",
                                            "media_type": "application/pdf",
                                            "data": _b64(pdf)}},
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

- [ ] **Step 4: Pin the fingerprint** (Task 3 must exist first, because `policy` imports `pages`; do Task 3 Step 3, then return here). Run: `PY -c "from worker.parsing.policy import fingerprint; print(fingerprint())"`, then paste the 16-character output in place of `REPLACE_WITH_STEP_4_OUTPUT` in `PINNED`.

- [ ] **Step 5: Run the tests.** Run: `PY -m pytest tests/test_parse_policy.py -v`. Expected: all PASS.

- [ ] **Step 6: Commit.** `git add search-service/worker/parsing/policy.py search-service/tests/test_parse_policy.py && git commit -m "feat(parse): one parse policy for both Sonnet transports"`

### Task 3: Page split, blank rule, stitch

**Files:** Create `search-service/worker/parsing/pages.py`; Test `search-service/tests/test_parse_pages.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_pages.py`:

```python
import io

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (DecodedStreamObject, DictionaryObject, NameObject)

from worker.parsing import pages


def _pdf(*kinds: str) -> bytes:
    """One page per kind: 'text' (Helvetica text), 'blank', 'drawing' (a
    vector shape, no text: a chart with no labels must NOT count as blank)."""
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
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
            stream.set_data(b"BT /F1 12 Tf 20 150 Td (Emissions fell 4.5 percent) Tj ET")
        else:
            stream.set_data(b"0 0 1 rg " + b" ".join(
                f"{x} {x} 40 40 re f".encode() for x in range(10, 250, 20)))
        page[NameObject("/Contents")] = w._add_object(stream)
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
    assert full[:3] == "one" and full[5:10] == "three"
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

# A page counts as blank only with no text layer, no image/form XObjects, and a
# content stream at most this long: nothing a model could transcribe. Vector
# charts and photo pages are NOT blank and are always sent.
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
    backend before it: pages joined by blank lines, empty pages skipped
    without renumbering the rest."""
    page_texts, boundaries, pos = [], [], 0
    for number in sorted(texts):
        text = (texts[number] or "").strip()
        if text:
            page_texts.append(text)
            pos += len(text) + 2
            boundaries.append({"page": number, "end_pos": pos - 2})
    return "\n\n".join(page_texts), boundaries
```

- [ ] **Step 4: Run the tests.** Run: `PY -m pytest tests/test_parse_pages.py -v`. Expected: PASS. (If `w._add_object` is not present in the installed pypdf, use `w.add_object`. Both exist across recent pypdf versions.)

- [ ] **Step 5: Commit.** `git add search-service/worker/parsing/pages.py search-service/tests/test_parse_pages.py && git commit -m "feat(parse): single-page split, blank-page rule, stitch"`

### Task 4: One page through OpenRouter

**Files:** Create `search-service/worker/parsing/openrouter.py`; Test `search-service/tests/test_parse_openrouter.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_openrouter.py`:

```python
import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import openrouter, policy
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
    text, cost = openrouter.parse_page(settings, PAGE)
    assert (text, cost) == ("# Title", 0.02)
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
    install(monkeypatch, ok("half", finish="max_tokens"), ok("half", finish="max_tokens"),
            ok("half", finish="max_tokens"))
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
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_openrouter.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `worker/parsing/openrouter.py`:**

```python
"""One page through OpenRouter, pinned to Anthropic's first-party endpoint.

Error classes:
  retryable (408/409/429/5xx, network): back off (honouring Retry-After) and retry
  page problem (truncated, refused, empty on a page with text): retry
  fatal (other 4xx; wrong model or provider served): stop the document now.
    Retrying a bad key or an exhausted budget only repeats the failure, and a
    page from another model would break corpus consistency.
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
    provider = (body.get("provider") or "").lower()
    if provider != "anthropic":
        raise FatalParseError(f"page served by provider {body.get('provider')!r}, not Anthropic")
    choice = (body.get("choices") or [{}])[0]
    native = choice.get("native_finish_reason")
    finish = _FINISH.get(native, native) if native else (choice.get("finish_reason") or "unknown")
    text = (choice.get("message") or {}).get("content") or ""
    cost = float((body.get("usage") or {}).get("cost") or 0.0)
    return text, finish, cost


def parse_page(settings, page: SourcePage) -> tuple[str, float]:
    """-> (normalized text, OpenRouter-billed cost). Raises PageError or FatalParseError."""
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
            last = f"{type(exc).__name__}"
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

  The served-model check is an exact match. The research's Responses-API example echoed `anthropic/claude-sonnet-5.5` for that route. If the Task 16 canary shows Chat Completions echoes a dated variant instead, widen the check to that one exact string. Never use a prefix match: `anthropic/claude-sonnet-5` would pass a prefix check against `…-5.5` routes reversed.

- [ ] **Step 4: Run the tests.** Run: `PY -m pytest tests/test_parse_openrouter.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git add search-service/worker/parsing/openrouter.py search-service/tests/test_parse_openrouter.py && git commit -m "feat(parse): OpenRouter page client pinned to Anthropic"`

### Task 5: Whole document, concurrency, startup check

**Files:** Create `search-service/worker/parsing/document.py`; Modify `search-service/worker/main.py:116`; Test: append to `tests/test_parse_openrouter.py`

- [ ] **Step 1: Write the failing tests.** Append to `tests/test_parse_openrouter.py`:

```python
from worker.parsing import document


def _pages(n, blank=()):
    return [SourcePage(i, b"%PDF-" + bytes([i]), 900, i in blank) for i in range(1, n + 1)]


def test_document_stitches_by_page_number_and_skips_blanks(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(4, blank={2}))
    sent = []
    monkeypatch.setattr(document, "parse_page",
                        lambda s, p: (sent.append(p.number), (f"text {p.number}", 0.01))[1])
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
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr(""))
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        document.check_parse_config(s)
    document.check_parse_config(Settings(parse_backend="pypdf"))  # no key needed
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_openrouter.py -v -k "document or refuse or oversized"`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `worker/parsing/document.py`:**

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
    """Called at worker start: a misconfigured parser stops the worker rather
    than failing every job it claims."""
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

- [ ] **Step 4: Add the startup check to `worker/main.py`.** After `settings = get_settings()` on line 116, add:

```python
    from worker.parsing.document import check_parse_config
    check_parse_config(settings)
```

- [ ] **Step 5: Run the tests.** Run: `PY -m pytest tests/test_parse_openrouter.py -v`. Expected: PASS.

- [ ] **Step 6: Commit.** `git add search-service/worker/parsing/document.py search-service/worker/main.py search-service/tests/test_parse_openrouter.py && git commit -m "feat(parse): parse a document page-parallel, fail as a whole"`

### Task 6: Wire the parse stage; delete Mistral

**Files:** Modify `search-service/worker/stages/parse.py`; Test `tests/test_parse_backend.py` (Task 1), `tests/test_worker_stages.py`, `tests/test_worker_pipeline.py`

- [ ] **Step 1: Update the cache tests in `tests/test_worker_stages.py`** (they are DB-backed and use the scratch DB fixture already in that file).
  - The backend-flip test (around line 778): change `PARSE_BACKEND` to `sonnet`, set `OPENROUTER_API_KEY` to `test-key` instead of `MISTRAL_API_KEY`, and monkeypatch `worker.stages.parse._parse_pdf` to `lambda content: ("OCR text from sonnet", [{"page": 1, "end_pos": 20}])`. Assert `(backend, model) == ("sonnet", f"claude-sonnet-5-5+{POLICY_VERSION}")`.
  - The model-upgrade test (around line 807): replace the `MISTRAL_OCR_MODEL` flip with a policy flip: `monkeypatch.setattr("worker.parsing.policy.POLICY_VERSION", "p2")`. Assert the second run re-parses and stamps `claude-sonnet-5-5+p2`. A policy bump must be a cache miss.
  - Delete the shrink-stamp test (around line 884), the `select_targets` test class (around line 1001) and `FakeMistralBatchAPI` with its tests (around lines 1073–1260). They test deleted code.
  - In `tests/test_worker_pipeline.py` around line 527, set `PARSE_BACKEND=sonnet` and `OPENROUTER_API_KEY=test-key`, and monkeypatch `worker.stages.parse._parse_pdf` in place of `_parse_pdf_mistral`. Update the docstring to say Sonnet.

  Add at the top of each file: `from worker.parsing.policy import POLICY_VERSION`.

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_parse_backend.py tests/test_worker_stages.py tests/test_worker_pipeline.py -v`. Expected: FAIL, because the stage still dispatches Mistral and stamps `mistral_ocr_model`.

- [ ] **Step 3: Edit `worker/stages/parse.py`.**
  - Delete lines 61–92 (the `MISTRAL_*` constants, `SHRINK_POLICY_TAG` and `_mb`), and lines 285–574 (`_mistral_auth_header`, `_assert_pages_preserved`, `_shrink_pdf`, `mistral_upload_and_sign`, `_mistral_delete_file`, `_parse_pdf_mistral`, `_split_pdf`, `_ocr_by_parts`, `_mistral_ocr_bytes`, `mistral_pages_to_text`). Remove `import subprocess` if nothing else uses it.
  - Replace `_parse_pdf` and `_parse_model` with:

```python
def _parse_pdf(content: bytes) -> tuple[str, list]:
    if get_settings().parse_backend == "sonnet":
        from worker.parsing import document
        return document.parse_document(content)
    return _parse_pdf_pypdf(content)


def _parse_model(settings) -> str:
    """The parser identity stamped beside cached text: '<model>+<policy version>'
    for sonnet, empty for pypdf (which has no model). The policy version is in
    the stamp so a prompt or budget change re-parses instead of serving old
    text. See worker/parsing/policy.py before bumping it."""
    if settings.parse_backend != "sonnet":
        return ""
    from worker.parsing.policy import POLICY_VERSION
    return f"{settings.parse_model}+{POLICY_VERSION}"
```

  - In `run()`, replace the `was_shrunk` and `stamp_model` block (lines 759–769) with `stamp_model = _parse_model(settings)`.
  - In the module docstring, change "OCR model upgrade" to "parser model or policy-version change".

- [ ] **Step 4: Run the parse-related tests.** Run: `PY -m pytest tests/test_parse_backend.py tests/test_parse_policy.py tests/test_parse_pages.py tests/test_parse_openrouter.py tests/test_worker_stages.py tests/test_worker_pipeline.py -v`. Expected: PASS. The DB-backed tests need the local Postgres from `./scripts/local-bootstrap.sh`; if it is down they skip, so start it rather than accept skips.

- [ ] **Step 5: Commit.** `git add -A search-service/worker search-service/tests && git commit -m "feat(parse): dispatch the Sonnet parser; remove Mistral OCR, shrink and split"`

### Task 7: Remove the rest of Mistral and Ghostscript

**Files:** Delete `search-service/scripts/batch_ocr.py`, `search-service/tests/test_batch_ocr_script.py`; Modify `search-service/scripts/parse_fixture.py`, `search-service/Dockerfile`, `search-service/tests/test_dockerfile_worker.py`, `.github/workflows/pr-check.yml`, `.env.example`, `search-service/tests/test_settings_secrets.py`, `search-service/tests/test_model_pins.py`

- [ ] **Step 1: Update the secret and pin tests.**
  - In `tests/test_settings_secrets.py`, rename `SENTINEL_MISTRAL` to `SENTINEL_OPENROUTER = "sk-or-SENTINEL-openrouter-value-do-not-render"` and pass `openrouter_api_key=` instead of `mistral_api_key=`. Replace `test_missing_mistral_key_is_still_falsy` with the same assertion on `openrouter_api_key`. Replace `test_mistral_auth_header_carries_the_real_key_not_the_mask` with:

```python
def test_openrouter_auth_header_carries_the_real_key_not_the_mask():
    from worker.parsing.openrouter import _auth_header
    assert _auth_header(_settings_with_secrets()) == f"Bearer {SENTINEL_OPENROUTER}"
```

  - Append to `tests/test_model_pins.py`:

```python
def test_parser_routes_name_the_same_model():
    """The cache stamps parse_model; the worker calls parse_openrouter_model.
    They must be one model, or batch-written rows would be stamped with a model
    the worker never calls."""
    s = get_settings()
    assert re.fullmatch(r"claude-sonnet-\d+(-\d+)?", s.parse_model), s.parse_model
    expected = "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", s.parse_model)
    assert s.parse_openrouter_model == expected
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_settings_secrets.py tests/test_model_pins.py -v`. The new pin test passes. The secret tests pass now that `openrouter_api_key` exists; the old Mistral tests are the ones being replaced. Expected after the edit: PASS.

- [ ] **Step 3: Delete Mistral and Ghostscript leftovers.**

```bash
git rm search-service/scripts/batch_ocr.py search-service/tests/test_batch_ocr_script.py
grep -n -i "ghostscript\|\bgs\b" search-service/Dockerfile search-service/tests/test_dockerfile_worker.py .github/workflows/pr-check.yml
```

  Then:
  - Remove `ghostscript` from the Dockerfile's apt line and delete its comment (line 18 area).
  - Delete the Ghostscript test in `test_dockerfile_worker.py` (line 114 area).
  - Delete the Ghostscript install step in `pr-check.yml` (line 167 area).
  - In `scripts/parse_fixture.py`, delete `parse_mistral` and its `"mistral": parse_mistral` entry, and remove the `mistral` line from the docstring.
  - In `.env.example`, replace the three Mistral lines (99–101) with:

```
# PARSE_BACKEND=pypdf                # pypdf | sonnet
# OPENROUTER_API_KEY=                # required when PARSE_BACKEND=sonnet (WRI org key)
```

- [ ] **Step 4: Run the whole Python suite.** Run: `PY -m pytest tests/ -q`. Expected: PASS. Then grep for leftovers: `git grep -n -i mistral -- search-service ':!search-service/data'`. Expected: only historical comments in tests and docs. Fix any code hit.

- [ ] **Step 5: Commit.** `git add -A && git commit -m "chore(parse): drop the Mistral batch script, fixture mode, and Ghostscript"`

### Task 8: Upload copy and comments

**Files:** Modify `src/app/api/admin/intake/route.ts:15-31`, `src/app/admin/upload/page.tsx:55-59,328-330`

- [ ] **Step 1: Rewrite the comments and user-facing text.** Keep `MAX_FILE_BYTES = 100 * 1024 * 1024` (the app buffers uploads in memory; production's app task has 1024 MB). In `route.ts`, replace the comment block that cites Mistral's 50 MB limit with:

```ts
// 100MB. The parser no longer limits document size: it sends one page per
// request (worker/parsing/), refusing only a single page over ~22MB. This cap
// exists because this route buffers the whole upload in memory.
```

  In `page.tsx`, replace the comment the same way. Change the help text "Files over 50MB are handled automatically — the OCR service caps out at 50MB, so the worker…" to "Select one or more PDF files (max 100MB each)."

- [ ] **Step 2: Run the JS checks.** Run: `npm run lint && npm test -- --silent`. Expected: PASS. If a snapshot or test asserts the old help text, update it.

- [ ] **Step 3: Commit.** `git add src && git commit -m "docs(upload): the parser has no document-size cap; the 100MB cap is memory"`

### Task 9: Add the Anthropic SDK (Batch script only)

**Files:** Modify `search-service/requirements.in`, regenerated `search-service/requirements.txt`

- [ ] **Step 1: Find the current release.** Run: `PY -m pip index versions anthropic`, and note the top version, V.
- [ ] **Step 2: Add the dependency.** Add `anthropic>=V   # scripts/batch_parse.py (one-time Batch rebuild)` to `requirements.in`, next to `openai`.
- [ ] **Step 3: Recompile the pins.** Run: `search-service/scripts/compile-requirements.sh`. Expected: `requirements.txt` gains `anthropic==…` plus its dependencies. Never hand-edit the `.txt`.
- [ ] **Step 4: Install locally.** Run: `PY -m pip install -r search-service/requirements.txt`, then `PY -c "import anthropic; print(anthropic.__version__)"`.
- [ ] **Step 5: Commit.** `git add search-service/requirements.in search-service/requirements.txt && git commit -m "build: add the anthropic SDK for the one-time Batch rebuild"`

### Task 10: The one-time Batch rebuild script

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
    results = {1: ("stop", "```\none\n```"), 3: ("stop", "three")}
    full, bounds, problems = bp.assemble_doc(doc, results)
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


def test_submit_refuses_over_budget(tmp_path):
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=40_000, budget_usd=100.0)
```

- [ ] **Step 2: Run them to see them fail.** Run: `PY -m pytest tests/test_batch_parse_script.py -v`. Expected: FAIL with `ImportError`.

- [ ] **Step 3: Create `scripts/batch_parse.py`:**

```python
"""One-time Sonnet re-parse of an environment's existing documents through the
Anthropic Message Batches API (half the per-token price of the worker's path),
written as parse-cache rows the worker then reuses.

Same parse policy as the worker (worker/parsing/policy.py, pages.py): same
model, prompt, budget, effort, page split, blank rule and validation. Rows are
stamped exactly as the worker stamps (parse_backend='sonnet',
parse_model='<model>+<POLICY_VERSION>'), so a re-ingest is a cache hit with
zero OpenRouter calls. Every step re-checks the policy fingerprint and refuses
to mix two policies in one run.

Steps (resumable; state lives in WORK):
  plan WORK --bucket B [--ids-file F]   select, download, split, estimate (read-only DB)
  submit WORK --budget-usd N            send pending pages (spends money)
  fetch WORK                            wait for batches; store results
  retry WORK                            resubmit errored/expired/failed pages
  assemble WORK                         per-document text; list incomplete docs
  load WORK [--apply] [--batch-size N]  write texts + enqueue re-ingest, N docs
                                        at a time, waiting for each group

Key: the Anthropic SDK reads ANTHROPIC_API_KEY or an `ant auth login` profile.
Never put the key in a file, a command line, or this repository.

Run from search-service/. DB-touching steps go through the environment helper,
which cds to the repo root, hence the inner cd:
  ../scripts/with-remote-env.sh production bash -c \
    'cd search-service && ./venv/bin/python -m scripts.batch_parse plan /path/WORK --bucket askwri-data'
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

# Estimate only, for the budget gate: half of the dense-page OpenRouter rate
# ($23 per 1,000 pages), so on the high side. `fetch` reports real spend from usage.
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


def _save(work: Path, name: str, obj) -> None:
    tmp = work / f".{name}.tmp"
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    tmp.replace(work / name)


# ---- plan ----------------------------------------------------------------

def cmd_plan(work: Path, bucket: str, ids_file: str | None) -> None:
    import boto3

    from app.db import get_pool
    work.mkdir(parents=True, exist_ok=True)
    (work / "pdfs").mkdir(exist_ok=True)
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
        docs[h] = {"document_id": doc_id, "external_id": ext, "pages": len(split),
                   "blank": [p.number for p in split if p.blank],
                   "layer_chars": {str(p.number): p.layer_chars for p in split}}
    send = sum(d["pages"] - len(d["blank"]) for d in docs.values())
    _save(work, "manifest.json", {"fingerprint": policy.fingerprint(), "stamp": stamp_model(),
                                  "docs": docs, "skipped": skipped})
    print(f"{len(docs)} documents, {send} pages to send, "
          f"{sum(len(d['blank']) for d in docs.values())} blank pages skipped, "
          f"{len(skipped)} documents skipped; estimate ${send * EST_USD_PER_PAGE:,.0f}")


# ---- submit / retry ------------------------------------------------------

def _pending(work: Path, m: dict, only: set[str] | None) -> list:
    model = get_settings().parse_model
    reqs = []
    for h, d in m["docs"].items():
        split = pg.split_pages((work / "pdfs" / f"{h}.pdf").read_bytes())
        for p in split:
            if p.blank:
                continue
            cid = custom_id(h, p.number)
            if only is None or cid in only:
                reqs.append(page_request(h, p, model))
    return reqs


def _submit(work: Path, reqs: list, budget_usd: float) -> None:
    import anthropic
    check_budget(len(reqs), budget_usd)
    client = anthropic.Anthropic()
    state = json.loads((work / "batches.json").read_text()) if (work / "batches.json").exists() else []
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
    """Latest result per custom_id across every fetched batch, in submit order."""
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


# ---- fetch ---------------------------------------------------------------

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
            print(f"{b['id']}: processing; waiting 60s")
            time.sleep(60)
        lines = []
        for r in client.messages.batches.results(b["id"]):
            row = {"custom_id": r.custom_id, "type": r.result.type, "finish": None, "text": ""}
            if r.result.type == "succeeded":
                msg = r.result.message
                row["finish"] = "stop" if msg.stop_reason == "end_turn" else (
                    "length" if msg.stop_reason == "max_tokens" else msg.stop_reason)
                row["text"] = "".join(c.text for c in msg.content if c.type == "text")
                tokens_in += msg.usage.input_tokens
                tokens_out += msg.usage.output_tokens
            lines.append(json.dumps(row, ensure_ascii=False))
        (work / "results" / f"{b['id']}.jsonl").write_text("\n".join(lines))
        b["fetched"] = True
        _save(work, "batches.json", state)
    usd = tokens_in / 1e6 * USD_PER_MTOK_IN + tokens_out / 1e6 * USD_PER_MTOK_OUT
    print(f"fetched; this run billed about ${usd:,.2f} ({tokens_in:,} in / {tokens_out:,} out)")


# ---- assemble ------------------------------------------------------------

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


# ---- load ----------------------------------------------------------------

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
        # Wait for the group before loading the next: between this write and
        # the document's embed stage its chunks still come from the old text,
        # so keep that window to one group's worth of documents.
        ids = [g[0] for g in group]
        while True:
            with get_pool().connection() as conn:
                open_ = conn.execute(
                    """SELECT count(*) FROM ingestion_jobs
                       WHERE document_id = ANY(%s) AND status IN ('queued','running')""",
                    (ids,)).fetchone()[0]
            if not open_:
                break
            print(f"group {i // batch_size + 1}: {open_} jobs open; waiting 30s")
            time.sleep(30)
        print(f"loaded {min(i + batch_size, len(todo))}/{len(todo)}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan"); p.add_argument("work"); p.add_argument("--bucket", required=True)
    p.add_argument("--ids-file")
    for name in ("submit", "retry"):
        p = sub.add_parser(name); p.add_argument("work"); p.add_argument("--budget-usd", type=float, required=True)
    for name in ("fetch", "assemble"):
        p = sub.add_parser(name); p.add_argument("work")
    p = sub.add_parser("load"); p.add_argument("work"); p.add_argument("--apply", action="store_true")
    p.add_argument("--batch-size", type=int, default=20)
    a = ap.parse_args(argv)
    work = Path(a.work)
    {"plan": lambda: cmd_plan(work, a.bucket, a.ids_file),
     "submit": lambda: cmd_submit(work, a.budget_usd),
     "retry": lambda: cmd_retry(work, a.budget_usd),
     "fetch": lambda: cmd_fetch(work),
     "assemble": lambda: cmd_assemble(work),
     "load": lambda: cmd_load(work, a.apply, a.batch_size)}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run the tests.** Run: `PY -m pytest tests/test_batch_parse_script.py -v`. Expected: PASS.

- [ ] **Step 5: Add a DB-backed load test** to `tests/test_worker_stages.py`, following the pattern of the existing scratch-DB fixtures there. It covers four things:
  - Seed one document with `content_hash='abc…'` and Mistral-stamped `document_texts`.
  - Write a WORK dir with a manifest carrying the current fingerprint and `texts/abc….json`.
  - Run `cmd_load(work, apply=True, batch_size=5)` with `worker.queue.enqueue` and the wait loop's job count patched to return 0. Assert the row now carries `('sonnet', 'claude-sonnet-5-5+p1')` and the new text, and that a second run reports 0 to load.
  - Run the parse stage on that document under `PARSE_BACKEND=sonnet` and assert a cache hit: `_parse_pdf` patched to `pytest.fail`.

  Run: `PY -m pytest tests/test_worker_stages.py -v -k batch_parse`. Expected: PASS.

- [ ] **Step 6: Commit.** `git add search-service/scripts/batch_parse.py search-service/tests && git commit -m "feat(parse): one-time Batch API rebuild writing worker-valid cache rows"`

### Task 11: Eval runner over the production policy

**Files:** Create `evaluation/parser-eval/run_adapter.py`; Modify `evaluation/parser-eval/README.md`

- [ ] **Step 1: Create `run_adapter.py`.** It runs the production policy and transports, not a copy, so Phase B measures what ships:

```python
"""Run the PRODUCTION parse policy over a parser-eval page set.

Unlike run_openrouter.py (which reproduces the evaluation), this imports
search-service/worker/parsing, so the prompt, budget, effort, routing pin,
normalization and validation are exactly what the worker and batch_parse.py
send. Outputs land where score_text_layer.py and score_v2_method.py read them.

Usage (from the repo root, search-service venv):
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> openrouter
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> anthropic
Keys: OPENROUTER_API_KEY (or search-service/.env.local); Anthropic via the SDK's
own resolution (ANTHROPIC_API_KEY or `ant auth login`). Never written to output.
"""
import json
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "search-service"))
from app.config import get_settings  # noqa: E402
from worker.parsing import openrouter, policy  # noqa: E402
from worker.parsing.pages import split_pages  # noqa: E402

SET, TRANSPORT = pathlib.Path(sys.argv[1]), sys.argv[2]
manifest = json.loads((SET / "manifest.json").read_text())
name = f"sonnet-{policy.POLICY_VERSION}-{TRANSPORT}"
out = SET / "adapter" / name
out.mkdir(parents=True, exist_ok=True)
settings = get_settings()


def one(ident: str) -> dict:
    page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
    t = time.monotonic()
    row = {"id": ident, "transport": TRANSPORT, "policy": policy.POLICY_VERSION,
           "fingerprint": policy.fingerprint()}
    try:
        if TRANSPORT == "openrouter":
            text, cost = openrouter.parse_page(settings, page)
            row.update(cost=cost)
        else:
            import anthropic
            msg = anthropic.Anthropic().messages.create(
                **policy.anthropic_params(settings.parse_model, page.pdf))
            finish = "stop" if msg.stop_reason == "end_turn" else msg.stop_reason
            text = policy.normalize("".join(c.text for c in msg.content if c.type == "text"))
            row.update(finish=finish, problem=policy.page_problem(text, finish, page.layer_chars),
                       input_tokens=msg.usage.input_tokens, output_tokens=msg.usage.output_tokens)
        (out / f"{ident}.md").write_text(text)
        row.update(status="ok", chars=len(text), html_table=policy.has_html_table(text))
    except Exception as e:  # noqa: BLE001: record and continue; scoring shows the gap
        row.update(status="error", error=type(e).__name__, detail=str(e)[:300])
    row["seconds"] = round(time.monotonic() - t, 2)
    print(ident, row["status"], row.get("chars"), flush=True)
    return row


idents = [f"{d['id']}--p{p}" for d in manifest["documents"] for p in d["selected_pdf_pages"]]
with ThreadPoolExecutor(4) as pool:
    rows = list(pool.map(one, idents))
(out / "results.json").write_text(json.dumps(rows, indent=2))
print("DONE", out)
```

- [ ] **Step 2: Add the README row.** Under Workflow in `evaluation/parser-eval/README.md`, add step `4c | run_adapter.py <set_dir> openrouter|anthropic | The production policy and transports (search-service/worker/parsing); outputs under <set>/adapter/<name>/, scored with steps 5 and 5b by passing that folder`.

- [ ] **Step 3: Commit.** `git add evaluation/parser-eval && git commit -m "eval(parser): run the production parse policy over a page set"`

### Task 12: Docs

**Files:** the doc files in the file map.

- [ ] **Step 1: Rewrite the stale passages.** For each item below, rewrite the existing text; don't append history. The worked Mistral history stays in the dated research and plan docs.
  - `docs/model-inventory-and-migration.md`:
    - Add a row: parser, `search-service/app/config.py` `parse_model` / `parse_openrouter_model`, `claude-sonnet-5-5`, effort `high` (adaptive thinking), via OpenRouter pinned to Anthropic, policy `p1`.
    - Replace "OCR `mistral-ocr-latest`" in the non-OpenAI line.
    - Correct the claim that OCR is priced in `usage_meter.py`: it never was. The worker logs OpenRouter's billed cost per document instead.
  - `docs/document-management.md`:
    - Parse row (§10.4 area, line 250): backends `pypdf`/`sonnet`, the per-page policy, the stamp `<model>+<policy version>`, the blank rule, fail-the-document, no document-size cap and the per-page ~22 MB limit.
    - Delete the transport, shrink and split paragraphs.
    - Replace the `batch_ocr.py` section (~line 330) with `batch_parse.py`.
    - Fix the `document_texts` writer column (line 63) and the stamps row (line 714: no `+gs300` going forward; old rows are replaced by the rebuild).
  - `docs/runbooks/pdf-parser-migration.md` §1 readiness: `sonnet` is the integrated backend and Mistral is removed. Fill §4's handoff table for this migration from this plan (adapter, output contract, cache identity, access, operator commands, preservation, recovery, acceptance).
  - `docs/runbooks/secret-rotation.md`: the worker secret's key list swaps `MISTRAL_API_KEY` for `OPENROUTER_API_KEY` (still 8 keys). The validation step calls `https://openrouter.ai/api/v1/key` for status only.
  - `docs/runbooks/qa-push-deploy.md` lines 205–245: stamps and force re-parse now describe `claude-sonnet-5-5+p1`.
  - `docs/runbooks/production-release.md` §Secrets Manager item: key names.
  - `CLAUDE.md` Env vars: add `PARSE_BACKEND` (`pypdf`|`sonnet`) and `OPENROUTER_API_KEY` (worker only); the parser model lives in `search-service/app/config.py`.

- [ ] **Step 2: Grep for leftovers.** Run: `git grep -n -i "mistral" -- docs/runbooks/*.md docs/document-management.md docs/model-inventory-and-migration.md CLAUDE.md .env.example`. Expected: only historical references (dated worked examples and research), each in past tense.

- [ ] **Step 3: Commit.** `git add -A docs CLAUDE.md && git commit -m "docs: Sonnet parser, one policy two transports, Mistral removed"`

### Task 13: Verify and open the PR (do not merge yet)

- [ ] **Step 1: Run the full suites.**

```bash
cd search-service && PY -m pytest tests/ -q
cd .. && npm test -- --silent && npm run lint && npm run format:check
```

  Expected: all PASS. Report any failure with its output.

- [ ] **Step 2: Open the PR.** Push the branch and open the PR against **`qa`**, never `main`. Title: `Sonnet 5.5 parser (OpenRouter + one-time Batch rebuild); remove Mistral OCR`. The body links this plan and states:
  - merging deploys qa, whose worker is at 0;
  - the **qa `INGESTION_WORKER_ENV` secret must swap `PARSE_BACKEND=mistral` → `sonnet`, add `OPENROUTER_API_KEY`, and drop `MISTRAL_API_KEY` before the qa worker is ever scaled up**. Otherwise it refuses to start: Literal validation and `check_parse_config`.
- [ ] **Step 3: Do not merge until Phase B passes.** If Phase B bumps the policy, that commit lands in this PR.

---

## Phase B — Quality gate (≈$10–20 in API calls, before any batch spend)

Inputs: the user's local evaluation sets (gitignored). These are the 8-page reference set built by `build_v2refs.py`, the 27-page hard set built by `build_set.py`, and the 100 ordinary pages built by `build_set.py … ordinary-100-selection.json`. Keys: an OpenRouter key and the user's Anthropic key, both from the user's own terminal.

### Task 14: Measure policy p1 through both transports

- [ ] **Step 1: Run each set through both transports.** For each SET, run `run_adapter.py SET openrouter` and `run_adapter.py SET anthropic`.
- [ ] **Step 2: Score the outputs.**
  - `score_text_layer.py SET SET/adapter/sonnet-p1-openrouter SET/adapter/sonnet-p1-anthropic` (hard and ordinary sets).
  - `score_v2_method.py <recovery-v2> out.json p1or=SET/adapter/sonnet-p1-openrouter p1an=SET/adapter/sonnet-p1-anthropic` (reference set). The script re-scores the original candidates as a control first, and they must reproduce the published numbers.
- [ ] **Step 3: Check the acceptance bar.** All of the following must hold:

| Measure | Bar (Sonnet as evaluated) |
|---|---|
| Reference prose edits / 5,600 chars | ≤ 2 (was 0) |
| Reference cells / 96 | **96** (was 80 through OpenRouter; the format rules target this) |
| Ordinary-100 numbers kept (token-weighted) | ≥ 99.8% (was 99.89%) |
| Hard-27 numbers kept | ≥ 99.8% (was 99.8%) |
| Outputs with HTML tables, wrapping fences or preamble | 0 (`grep -l "<table" …`; read the first line of each `.md`) |
| `status == "error"` or a `problem` in `results.json` | 0 |
| **Transport parity** (OpenRouter vs Anthropic, same pages) | numbers kept within 0.1 pt per set; reference cells equal; median output tokens within 15% |
| Cost per 1,000 ordinary pages | recorded; expected ≤ $18.52 OpenRouter (the format rules should lower it) |

- [ ] **Step 4: Decide.**
  - If a bar fails because of a format rule, edit `FORMAT_RULES`, bump `POLICY_VERSION` to `p2`, re-pin the fingerprint, and repeat Task 14.
  - If parity fails, the transports are not sending the same thing. Compare `usage` output tokens to see whether OpenRouter's `reasoning.effort` mapping differs from `output_config.effort`. Fix the body in `policy.openrouter_body`, under test, before any batch.
- [ ] **Step 5: Record the result.** Write `docs/research/2026-12-0X-sonnet-policy-p1-gate.md` with the table, both transports and the cost per page. Commit it to the PR, then merge the PR to `qa`.

---

## Phase C — One-time Batch rebuild (user's Anthropic key)

Run from the main checkout on `qa` after the merge, with the venv (`search-service/venv`). The user runs every command that uses their key, in their own terminal. `WORK` is a durable local directory outside the repo, for example `~/askwri-parse-rebuild-2026-12/`. It holds the PDFs and the text archive; back it up.

### Task 15: Plan the batch against production

- [ ] **Step 1: Run `plan`** (read-only DB; reads S3):

```bash
./scripts/with-remote-env.sh production bash -c 'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/askwri-parse-rebuild-2026-12 --bucket askwri-data'
```

  Expected: about 619 documents, about 30,000 pages to send, a count of blank pages skipped, a skipped list (missing PDFs), and an estimate.
  - Confirm the bucket name and that S3 keys resolve. The worker's `DOCUMENTS_S3_BUCKET` is in the task definition: read the non-secret value with `aws ecs describe-task-definition … | jq '.taskDefinition.containerDefinitions[].environment[] | select(.name=="DOCUMENTS_S3_BUCKET")'`.
  - Explain every skipped document before going on.
- [ ] **Step 2: Set spending caps** (cost lever 5). The user sets a **workspace spend limit** on their Anthropic account at about 1.25× the estimate. In OpenRouter, set a **credit limit on the WRI key** at the agreed monthly day-to-day budget.

### Task 16: Canary — 4 documents, both paths, end to end

- [ ] **Step 1: Pick the canaries.** Write the UUIDs of four short production documents (en, zh, es, pt; one with a table and one with a chart) to `~/canary-ids.txt`.
- [ ] **Step 2: Run the canary batch end to end in its own WORK:**

```bash
./scripts/with-remote-env.sh production bash -c 'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/askwri-canary --bucket askwri-data --ids-file ~/canary-ids.txt'
cd search-service && ./venv/bin/python -m scripts.batch_parse submit ~/askwri-canary --budget-usd 5
./venv/bin/python -m scripts.batch_parse fetch ~/askwri-canary
./venv/bin/python -m scripts.batch_parse assemble ~/askwri-canary
```

  Expected: 4 assembled, 0 incomplete, real spend printed. Read each `texts/*.json` against its PDF.
- [ ] **Step 3: Exercise the OpenRouter path with the WRI org key.** This is the first run on WRI's account, which research §7.4 says is still owed. Run `run_adapter.py` with the WRI key on the reference set's openrouter transport. Confirm:
  - every row is `ok`;
  - the served model and provider checks passed;
  - `zdr: true` was accepted. If it is rejected, stop and ask the user whether to drop ZDR.

### Task 17: Full batch

- [ ] **Step 1: Submit.** Run `submit ~/askwri-parse-rebuild-2026-12 --budget-usd <estimate × 1.1>`. Expected: about 1–2 batches (200 MB each), with ids printed.
- [ ] **Step 2: Fetch.** Run `fetch` (it polls, usually within an hour, at most 24 h). Then run `retry` and `fetch` until `retry` reports 0 pages, or the same pages keep failing.
- [ ] **Step 3: Assemble.** Run `assemble`.
  - Expected: most documents assembled. `incomplete.json` lists the rest with page-level reasons (refusals, truncation, empty output).
  - Those documents get no Batch text. They re-parse through the worker (OpenRouter) at re-ingest; any that fail there land in review naming the page.
  - Record the counts and the real spend in the migration record (`pdf-parser-migration.md` §12).

---

## Phase D — Validate on qa

### Task 18: Make qa a copy of production, then baseline

- [ ] **Step 1: Confirm no qa-only work is lost.** qa's worker has been at 0 since 2026-11-26, and #509 synced qa's 58 unique documents into production. Check with `./scripts/sync-corpus.sh qa production` (dry run). Expected: 0 documents to copy. If not 0, stop and resolve with the user.
- [ ] **Step 2: Clone production into qa.** Run `./scripts/clone-corpus.sh production qa`, following `docs/runbooks/prod-cutover-multilingual-v3.md` for the direction. This TRUNCATEs qa's corpus tables, which is the intended refresh. Then run `./scripts/fingerprint-corpus.sh production qa`. Expected: parity.
- [ ] **Step 3: Rebuild search state on qa** (sparse rebuild and reindex) per `docs/runbooks/qa-push-deploy.md`. Then record a **Mistral baseline**: `npm run eval:qa` (save the output under `evaluation/baselines/2026-12-0X-qa-mistral-prod-clone*`), and capture cite scores with `search-service/scripts/capture_cite_scores.py`.

### Task 19: Load and re-ingest on qa

- [ ] **Step 1: Update the qa secret (user).** Rebuild the qa `INGESTION_WORKER_ENV` secret by allowlist (secret-rotation runbook): `PARSE_BACKEND=sonnet`, plus `OPENROUTER_API_KEY` (the WRI key, validated against `https://openrouter.ai/api/v1/key` first), minus `MISTRAL_API_KEY`. Redeploy qa with `gh workflow run deploy-qa.yml --ref qa`. Verify the task-def digest changed, without printing the value.
- [ ] **Step 2: Scale the qa worker up for the run.** `aws ecs update-service --region us-east-2 --cluster askwri-app-qa-cluster --service askwri-app-qa-ingestion-worker --desired-count 1`. Check the logs for `Ingestion worker started`, with no `refusing to start`.
- [ ] **Step 3: Dry-run the load.** Run:

```bash
./scripts/with-remote-env.sh qa bash -c 'cd search-service && ./venv/bin/python -m scripts.batch_parse load ~/askwri-parse-rebuild-2026-12'
```

  Expected: about 619 targets and the count to load. Then repeat with `--apply`. It loads 20 documents, waits for their jobs, and moves on.
- [ ] **Step 4: Prove it was parsed once.**
  - Worker logs show `parse cache hit, skipping OCR` for every loaded document, and no `sonnet parse:` lines except for documents in `incomplete.json`.
  - The OpenRouter key's usage page shows only those documents' spend.
  - SQL: `SELECT parse_backend, parse_model, count(*) FROM document_texts GROUP BY 1,2` shows `sonnet | claude-sonnet-5-5+p1` for all but the incomplete documents. Those re-parse through the worker and land either as `sonnet` or in review.
- [ ] **Step 5: Scale the qa worker back to 0** with the same command and `--desired-count 0`. The tfvars value also restores it at the next deploy.

### Task 20: Acceptance on qa

- [ ] **Step 1: Run the sparse rebuild and reindex** per `qa-push-deploy.md`. `SPARSE_EN_HANDLES=true` must match qa.tfvars.
- [ ] **Step 2: Run the evals.** Run `npm run eval:qa` against the Task 18 baseline, and `npm run eval:cite` (local search service pointed at qa per its doc). Re-derive `cite_logit_floor` with `capture_cite_scores.py` + `analyze_cite_scores.py`; every corpus change requires it.
- [ ] **Step 3: Gate.** Use the runbook's §10 table: coverage, extraction spot-checks (2 documents per language against source pages), provenance (citations land on the right page), preservation (`human`/`external` metadata and tags untouched; mirror-script guards not needed because only `document_texts` and re-ingest wrote), search (no eval regression beyond agreed noise). Record the result in `docs/research/2026-12-0X-sonnet-rebuild-qa-acceptance.md`.
- [ ] **Step 4: Ship the cite floor.** If the cite floor moved, change it in `search-service/app/config.py` in a small PR to `qa`, with the derivation numbers in the comment.

---

## Phase E — Production

### Task 21: Release, then load

- [ ] **Step 1: Read the release runbook first.** Read `docs/runbooks/production-release.md` start to finish. This release ships the code (and any cite-floor change) by its procedure: reconcile branches, assert the live image SHA, and update the worker by hand if needed (§0).
  - **Do not run `mirror-qa-to-production.sh` for this migration.** Production is the primary environment; its data is changed only by the Task 21 load.
- [ ] **Step 2: Update the production secret (user)**, in the same release, before the worker rolls: `--env production` `INGESTION_WORKER_ENV` gets `PARSE_BACKEND=sonnet`, plus `OPENROUTER_API_KEY`, minus `MISTRAL_API_KEY`. Without it, the new worker refuses to start. That is loud, not silent, but it is an outage of ingestion.
- [ ] **Step 3: Take the recovery point.** `aws rds create-db-snapshot --region us-east-2 --db-instance-identifier askwri-db1 --db-snapshot-identifier askwri-db1-pre-sonnet-load-2026-12-XX`. Wait for `available`, and record the id in the migration record.
- [ ] **Step 4: Load into production.** Run `load` with `--apply` through `with-remote-env.sh production`, in groups of 20 as on qa. Each group's documents leave search while processing and are restored to their prior status at publish (#310), so run in a low-traffic window.
- [ ] **Step 5: Catch up documents the batch missed.** These are uploads after Task 15 (Mistral-stamped) plus anything in `incomplete.json`. List them with `SELECT id FROM documents d JOIN document_texts t ON t.document_id=d.id WHERE d.status<>'withdrawn' AND t.parse_backend='mistral'`, then re-ingest those ids with `scripts.reingest_all --ids …` through `with-remote-env.sh production`. They parse through OpenRouter.
- [ ] **Step 6: Rebuild production search state.** Run the sparse rebuild, then reindex, then `./scripts/fingerprint-corpus.sh qa production`. Expected: the document texts match for every document both hold. Production may have new documents that qa lacks; explain each.
- [ ] **Step 7: Check production.** Use the runbook's production checks. Spot-check citations on 4 documents (en/zh/es/pt).

### Task 22: Close out

- [ ] **Step 1: Revoke the Mistral key** in Mistral's console, only after Task 21 Step 7 passes.
- [ ] **Step 2: Keep the archive.** Keep `WORK` (PDF copies and texts) until the next production release confirms nothing needs it, then delete the PDF copies. The texts are the rebuild's record.
- [ ] **Step 3: Update the migration record** (runbook §12): final spend for Batch and OpenRouter, counts, incomplete documents and their outcomes.

---

## Self-review notes

- **Spec coverage:**
  - Sonnet via OpenRouter: Tasks 2, 4, 5, 6.
  - Model settings harmonized: Tasks 1 and 7, with the pin test in `config.py`.
  - Key storage: Tasks 13, 19 and 21, plus the docs in Task 12.
  - Mistral removed: Tasks 6 and 7.
  - Quality and consistency: Task 2 (format rules, one policy, routing pin, validation), Task 4 (served-model check), Task 14 (eval gate and transport parity).
  - Cost levers 1–6: Task 2 (format rules), Task 3 (blank skip), Task 4 (page retry, fast stop), Task 15 (manifest exclusions), Task 15 Step 2 (caps), Task 2 (policy-version guard). Batch: Tasks 10, 15–17.
  - Parse once: Task 19 Step 4 proves it.
  - Production as primary: Phases D and E, with no mirror.
- **Known judgement calls to confirm in review:**
  - `zdr: true` (Task 16 Step 3).
  - The served-model check's tolerance (Task 4 note).
  - Groups of 20 during `load`. This bounds the window in which a document's chunks still point at its old text.
