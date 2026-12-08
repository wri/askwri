# Metadata Judge and Auto-Promote Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A System One decision model verifies each document's seven LLM-extracted metadata fields and auto-promotes `needs_review` documents whose weakest field clears a calibrated threshold, leaving them marked as judge-promoted for human spot-checks.

**Architecture:** A new worker stage `judge` (after `publish`) sends one request per document to OpenRouter's Decisions API (`typesafe/jev-1.14`, WRI's key) with one Noul question per field; `score = min(p)`; promote when `score >= JUDGE_THRESHOLD`. Every run appends a `metadata_judgments` row; promotion sets `documents.verified_by='judge'` and audits `source='judge'`. The admin UI lists judge-promoted documents for spot-checks and shows per-field probabilities. The threshold is calibrated beforehand on the 140 human-reviewed production documents.

**Tech Stack:** Python 3.12 worker (psycopg 3, requests, pydantic-settings, pytest), Next.js 16 + TypeORM 0.3 (Jest), Postgres, OpenRouter Decisions API.

**Spec:** `docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md`

**Where this plan departs from the spec, and why**

- `article_type` questions name example types, not a vocabulary: the extractor has no fixed type list (`parse.py` prompt gives examples only), so there is no vocabulary to offer.
- Calibration runs locally with WRI's key exported from the worker task definition (`scripts/with-worker-key.sh`), because it must run before the code ships, and the worker image is the only place the key lives.
- QA verification is a backlog dry run against QA's database, not a canary ingest: QA's worker is scaled to 0 (`terraform/environments/qa.tfvars:128`, QA is a mirror).
- Spec §5.1's augmentation (external-gold re-extraction) is a gate in Task 9, not a task: if the labelled set is too thin, stop and plan it then.
- The backfill and calibration CLIs live under `search-service/worker/`, not `scripts/`: the image copies only `app/` and `worker/`.
- A document where every field has `human`/`external` provenance scores 1.0 (nothing to doubt) and is promoted.

---

## Ground rules for every task

- Work in the worktree: `/Users/davidgutelius/dev/askwrimvp/.worktrees/judge-autopromote` (branch `feature/judge-autopromote`). All paths below are relative to it.
- One command per Bash call (no `&&`, `;`, pipes, or `VAR=x cmd`; use `export` first).
- Python tests: `cd search-service` then `./venv/bin/python -m pytest <path> -v`. DB-backed Python tests need the local stack (Task 0) and `export DATABASE_URL=postgresql://askwri:password@localhost:5432/askwri` (any reachable DB; the stage tests create their own scratch DB).
- Jest DB tests: `npm run test:db -- <pattern>` (uses the local `qa` database).
- Commit messages: no `Co-Authored-By` trailer. End each with:
  `Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF`
- **Never** push to `main` or `production`. The PR targets `qa`.

## File map

| File | Responsibility |
|---|---|
| `src/db/migrations/1796688000000-MetadataJudge.ts` (new) | `metadata_judgments` table, `documents.verified_by` |
| `src/db/entities/Document.entity.ts` | `verifiedBy` column |
| `search-service/app/config.py` | `judge_*` settings |
| `search-service/worker/judge.py` (new) | Pure: questions, answer parsing, score |
| `search-service/worker/judge_client.py` (new) | OpenRouter Decisions transport |
| `search-service/worker/stages/judge.py` (new) | `judge_document()` (DB) + `@stage("judge")` |
| `search-service/worker/stages/__init__.py` | `STAGE_ORDER` + lazy import |
| `search-service/worker/judge_backlog.py` (new) | Backfill CLI (dry-run default) |
| `search-service/worker/judge_calibrate.py` (new) | Calibration: label reconstruction, collect, report |
| `scripts/with-worker-key.sh` (new) | Export the worker's `OPENROUTER_API_KEY` from ECS without printing it |
| `search-service/tests/test_judge_unit.py` (new) | judge.py + judge_client.py unit tests |
| `search-service/tests/test_judge_calibrate.py` (new) | Calibration pure-function tests |
| `search-service/tests/test_worker_stages.py` | `TestJudgeStage`, `TestJudgeBacklog` |
| `search-service/tests/test_worker_pipeline.py` | Hermetic judge stub; final stage is `judge` |
| `src/lib/judge.ts` (new) | Shared judge types, `weakestField`, `judgeReason`, field labels |
| `src/db/queries/reviewQueue.ts` | Judge info on queue rows; `getJudgePromoted()` |
| `src/app/api/admin/review-queue/route.ts` | `?view=judge` |
| `src/db/queries/documentsAdmin.ts` | `verifiedBy` transitions, `verifyDocument()`, `latestJudgment` in detail |
| `src/app/api/admin/documents/[id]/verify/route.ts` (new) | Confirm endpoint |
| `src/app/admin/components/JudgePanel.tsx` (new) | Per-field probabilities + Confirm |
| `src/app/admin/review/page.tsx` | Judge-promoted section, "why flagged" |
| `src/app/admin/documents/[id]/page.tsx` | Mount `JudgePanel` |
| `src/app/admin/guide/page.tsx`, `src/app/admin/components/StatusChip.tsx`, `src/app/admin/layout.tsx` | User-facing copy |
| `CLAUDE.md`, `docs/document-management.md`, `docs/runbooks/local-testing.md`, `search-service/worker/stages/publish.py` (docstring) | Engineering docs |

---

### Task 0: Worktree setup

**Files:** none

- [ ] **Step 1: Link the Python venv and install Node deps**

```bash
ls /Users/davidgutelius/dev/askwrimvp/.worktrees/judge-autopromote/search-service/venv
```
If it is missing:
```bash
ln -s /Users/davidgutelius/dev/askwrimvp/search-service/venv /Users/davidgutelius/dev/askwrimvp/.worktrees/judge-autopromote/search-service/venv
```
Then:
```bash
npm ci
```

- [ ] **Step 2: Bring up the local stack**

```bash
./scripts/local-bootstrap.sh
```
Expected: ends with the admin user created; Postgres on :5432, MinIO on :9000.

- [ ] **Step 3: Baseline tests pass before any change**

```bash
npm test
```
```bash
cd search-service
```
```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k Publish -v
```
Expected: all PASS. If not, stop and report; do not build on a red baseline.

---

### Task 1: Migration and entity column

**Files:**
- Create: `src/db/migrations/1796688000000-MetadataJudge.ts`
- Modify: `src/db/entities/Document.entity.ts` (after `metadataSource`)

- [ ] **Step 1: Write the migration**

```ts
import { MigrationInterface, QueryRunner } from 'typeorm'

/**
 * Metadata judge (docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md).
 *
 * metadata_judgments — one row per judge run, appended by the Python worker
 * (worker/stages/judge.py). Never updated: a threshold change can be replayed
 * from the stored per-field probabilities without new model calls.
 *
 * documents.verified_by — who vouched for a searchable document's metadata:
 * 'judge' (auto-promoted, not yet human-checked) or 'human'. NULL on rows that
 * predate the judge; only 'judge' drives any UI.
 */
export class Migration1796688000000 implements MigrationInterface {
  name = 'Migration1796688000000'

  public async up(q: QueryRunner): Promise<void> {
    await q.query(`
      CREATE TABLE metadata_judgments (
        id          uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        model       text NOT NULL,
        fields      jsonb NOT NULL DEFAULT '{}'::jsonb,
        score       numeric,
        threshold   numeric NOT NULL,
        promoted    boolean NOT NULL DEFAULT false,
        error       text,
        created_at  timestamptz NOT NULL DEFAULT now()
      )`)
    await q.query(
      `CREATE INDEX idx_metadata_judgments_document
         ON metadata_judgments (document_id, created_at DESC)`,
    )
    await q.query(`ALTER TABLE documents ADD COLUMN verified_by text`)
    await q.query(
      `ALTER TABLE documents ADD CONSTRAINT chk_documents_verified_by
         CHECK (verified_by IN ('judge', 'human'))`,
    )
  }

  public async down(q: QueryRunner): Promise<void> {
    await q.query(
      `ALTER TABLE documents DROP CONSTRAINT IF EXISTS chk_documents_verified_by`,
    )
    await q.query(`ALTER TABLE documents DROP COLUMN IF EXISTS verified_by`)
    await q.query(`DROP TABLE IF EXISTS metadata_judgments`)
  }
}
```

- [ ] **Step 2: Add the entity column** in `src/db/entities/Document.entity.ts`, directly after the `metadataSource` column:

```ts
  // Who vouched for this document's metadata: 'judge' (auto-promoted by the
  // metadata judge, not yet human-checked) or 'human'. NULL before the judge.
  @Column('text', { name: 'verified_by', nullable: true })
  verifiedBy!: string | null
```

- [ ] **Step 3: Run the migration locally and check it**

```bash
npm run migration:run
```
Expected: `Migration Migration1796688000000 has been executed successfully.`
```bash
/opt/homebrew/opt/libpq/bin/psql postgresql://askwri:password@localhost:5432/askwri -c "\d metadata_judgments"
```
Expected: the nine columns above. Then prove `down` works and re-apply:
```bash
npm run migration:revert
```
```bash
npm run migration:run
```

- [ ] **Step 4: Commit**

```bash
git add src/db/migrations/1796688000000-MetadataJudge.ts src/db/entities/Document.entity.ts
```
```bash
git commit -m "feat(judge): metadata_judgments table and documents.verified_by" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 2: Judge settings

**Files:**
- Modify: `search-service/app/config.py` (after `quality_min_chars_per_page`)

- [ ] **Step 1: Add the settings**

```python
    # Metadata judge (docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md).
    # A System One decision model through OpenRouter's Decisions API, on the
    # same WRI key as the parser (openrouter_api_key). Pinned, never an alias:
    # judge_threshold is calibrated against this exact model
    # (worker/judge_calibrate.py, evaluation/judge/).
    judge_model: str = "typesafe/jev-1.14"
    judge_threshold: float = 0.7      # replaced by the calibrated value in plan Task 9
    judge_autopromote: bool = True    # False: score and record, never promote
    judge_text_chars: int = 12000     # same window the extractor reads (parse.py)
    judge_timeout_s: float = 60.0
```

- [ ] **Step 2: Check it loads**

```bash
cd search-service
```
```bash
./venv/bin/python -c "from app.config import get_settings; s = get_settings(); print(s.judge_model, s.judge_threshold, s.judge_autopromote)"
```
Expected: `typesafe/jev-1.14 0.7 True`

- [ ] **Step 3: Commit**

```bash
git add search-service/app/config.py
```
```bash
git commit -m "feat(judge): judge settings" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 3: `worker/judge.py` — questions, answers, score

**Files:**
- Create: `search-service/worker/judge.py`
- Test: `search-service/tests/test_judge_unit.py`

- [ ] **Step 1: Write the failing tests** (`search-service/tests/test_judge_unit.py`)

```python
"""Unit tests for the metadata judge's pure logic and its OpenRouter transport.
No database, no network."""
import pytest

from worker.judge import (
    FIELDS, JudgeError, build_questions, doc_score, parse_answers, weakest_field,
)

_VALUES = {
    "title": "Business Air Travel and Climate",
    "title_en": "Business Air Travel and Climate",
    "authors": "Hernandez, Mindy; Xu, Shengyin",
    "doi": "10.46830/wriwp.20.00148",
    "year_published": 2021,
    "article_type": "Working Paper",
    "wri_primary_office": "WRI Global",
}


class TestBuildQuestions:
    def test_one_noul_per_field_with_value_in_instructions(self):
        questions, skipped = build_questions(_VALUES, {}, None)
        assert list(questions) == FIELDS
        assert skipped == {}
        for f, q in questions.items():
            assert q["type"] == "noul"
            assert set(q["criteria"]) == {"true", "false"}
        assert "Hernandez, Mindy; Xu, Shengyin" in questions["authors"]["instructions"]
        assert "2021" in questions["year_published"]["instructions"]

    def test_empty_value_asks_the_absence_question(self):
        values = {**_VALUES, "doi": None, "authors": "  "}
        questions, _ = build_questions(values, {}, None)
        assert "no DOI" in questions["doi"]["instructions"]
        assert "no authors" in questions["authors"]["instructions"]

    def test_trusted_provenance_is_skipped(self):
        questions, skipped = build_questions(
            _VALUES, {"authors": "human", "doi": "external", "title": "llm"}, None)
        assert "authors" not in questions and "doi" not in questions
        assert "title" in questions
        assert skipped == {"authors": "human", "doi": "external"}

    def test_office_vocabulary_is_listed(self):
        questions, _ = build_questions(_VALUES, {}, {"WRI India", "WRI Global"})
        assert "WRI Global; WRI India" in questions["wri_primary_office"]["instructions"]

    def test_braces_in_a_value_are_not_format_fields(self):
        questions, _ = build_questions({**_VALUES, "title": "A {weird} title"}, {}, None)
        assert "A {weird} title" in questions["title"]["instructions"]


class TestParseAnswers:
    def _body(self, answers):
        return {"model": "typesafe/jev-1.14", "answers": answers}

    def test_reads_noul_probabilities(self):
        body = self._body({"title": {"type": "noul", "noul": 0.93, "confidence": 0.86},
                           "doi": {"type": "noul", "noul": 0.2}})
        assert parse_answers(body, ["title", "doi"]) == {"title": 0.93, "doi": 0.2}

    def test_missing_answer_is_an_error(self):
        with pytest.raises(JudgeError, match="no answer for doi"):
            parse_answers(self._body({"title": {"type": "noul", "noul": 0.9}}), ["title", "doi"])

    def test_refusal_is_an_error(self):
        with pytest.raises(JudgeError, match="refused title"):
            parse_answers(self._body({"title": {"type": "refusal"}}), ["title"])

    @pytest.mark.parametrize("answer", [
        {"type": "noul", "noul": 1.5},
        {"type": "noul", "noul": "0.9"},
        {"type": "noul", "noul": True},
        {"type": "choice", "choice": "yes"},
    ])
    def test_malformed_answer_is_an_error(self, answer):
        with pytest.raises(JudgeError, match="malformed answer for title"):
            parse_answers(self._body({"title": answer}), ["title"])

    def test_no_answers_object_is_an_error(self):
        with pytest.raises(JudgeError, match="no answers object"):
            parse_answers({"model": "x"}, ["title"])


class TestScore:
    def test_weakest_field_decides(self):
        assert doc_score({"title": 0.95, "authors": 0.41}) == 0.41
        assert weakest_field({"title": 0.95, "authors": 0.41}) == "authors"

    def test_nothing_asked_scores_one(self):
        assert doc_score({}) == 1.0
        assert weakest_field({}) is None
```

- [ ] **Step 2: Run to confirm failure**

```bash
cd search-service
```
```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -v
```
Expected: FAIL — `ModuleNotFoundError: No module named 'worker.judge'`.

- [ ] **Step 3: Implement** `search-service/worker/judge.py`

```python
"""Metadata judge: what to ask a System One model about a document's extracted
metadata, how to read its answers, and how to reduce them to one score.

Pure functions. Transport: worker/judge_client.py. DB side and the pipeline
stage: worker/stages/judge.py. Design:
docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md

One Noul per field, phrased so a high probability means "this value is right".
The document's score is the WEAKEST field's probability: one doubtful field
keeps the document in review, and the verdict names that field.
"""

# The fields the extractor writes (parse.py _EXTRACT_FIELDS), in that order.
FIELDS = ["title", "title_en", "authors", "doi", "year_published",
          "article_type", "wri_primary_office"]

# Provenance the judge never second-guesses: a person or WRI's catalog set it.
TRUSTED_SOURCES = {"human", "external"}


class JudgeError(RuntimeError):
    """No verdict: the call failed or the answer was unusable. Recorded."""


class JudgeUnavailable(JudgeError):
    """The judge is not configured here (no key). Not recorded as a judgment."""


_PRESENT = {
    "title": "Is `{v}` the title of the document in `document_text`, as printed "
             "on it? A subtitle joined after a colon counts as part of the title.",
    "title_en": "Is `{v}` the English title of the document in `document_text`: "
                "its own English title if it prints one, otherwise an accurate "
                "English translation of its title?",
    "authors": "Is `{v}` the complete author list of the document in "
               "`document_text`: the people and organizations credited as its "
               "authors, separated by semicolons?",
    "doi": "Is `{v}` the DOI of the document in `document_text` itself, not the "
           "DOI of a work it cites?",
    "year_published": "Is {v} the year the document in `document_text` was "
                      "published, not a year of its data, events, or cited works?",
    "article_type": "Is `{v}` an accurate publication type for the document in "
                    "`document_text`? Types are labels such as Working Paper, "
                    "Report, Article, Technical Note, Practice Note.",
    "wri_primary_office": "Is `{v}` the WRI geographic office primarily "
                          "responsible for the document in `document_text`? {vocab}",
}
_ABSENT = {
    "title": "Does the document in `document_text` print no title at all?",
    "title_en": "Does the document in `document_text` print no title at all?",
    "authors": "Does the document in `document_text` credit no authors at all?",
    "doi": "Does the document in `document_text` state no DOI for itself?",
    "year_published": "Does the document in `document_text` give no way to tell "
                      "the year it was published?",
    "article_type": "Does the document in `document_text` give no indication of "
                    "its publication type?",
    "wri_primary_office": "Does the document in `document_text` give no basis to "
                          "assign it a WRI geographic office? {vocab}",
}
_PRESENT_CRITERIA = {
    "true": "The value is correct for this document.",
    "false": "The value is wrong, incomplete, or belongs to something else.",
}
_ABSENT_CRITERIA = {
    "true": "Correct: the document does not state it.",
    "false": "Wrong: the document does state it.",
}


def _is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def build_questions(values: dict, provenance: dict | None,
                    office_vocab: set[str] | None) -> tuple[dict, dict]:
    """Return (questions keyed by field, {skipped field: its provenance})."""
    vocab = ("WRI's offices are: " + "; ".join(sorted(office_vocab)) + ".") if office_vocab else ""
    questions, skipped = {}, {}
    for f in FIELDS:
        source = (provenance or {}).get(f)
        if source in TRUSTED_SOURCES:
            skipped[f] = source
            continue
        value = values.get(f)
        if _is_empty(value):
            text, criteria = _ABSENT[f].format(vocab=vocab), _ABSENT_CRITERIA
        else:
            text = _PRESENT[f].format(v=str(value).strip(), vocab=vocab)
            criteria = _PRESENT_CRITERIA
        questions[f] = {"type": "noul", "instructions": text.strip(), "criteria": criteria}
    return questions, skipped


def parse_answers(body, asked: list[str]) -> dict[str, float]:
    """Field -> P(value correct). Raises JudgeError on anything unexpected."""
    answers = body.get("answers") if isinstance(body, dict) else None
    if not isinstance(answers, dict):
        raise JudgeError("response has no answers object")
    out = {}
    for f in asked:
        answer = answers.get(f)
        if not isinstance(answer, dict):
            raise JudgeError(f"no answer for {f}")
        if answer.get("type") == "refusal":
            raise JudgeError(f"model refused {f}")
        p = answer.get("noul")
        if (answer.get("type") != "noul" or isinstance(p, bool)
                or not isinstance(p, (int, float)) or not 0.0 <= p <= 1.0):
            raise JudgeError(f"malformed answer for {f}: {answer!r}"[:200])
        out[f] = float(p)
    return out


def doc_score(ps: dict[str, float]) -> float:
    """The weakest field decides. Nothing asked (every field trusted) scores 1.0."""
    return min(ps.values()) if ps else 1.0


def weakest_field(ps: dict[str, float]) -> str | None:
    return min(ps, key=ps.get) if ps else None
```

- [ ] **Step 4: Run tests**

```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -v
```
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/judge.py search-service/tests/test_judge_unit.py
```
```bash
git commit -m "feat(judge): question building, answer parsing, weakest-field score" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 4: `worker/judge_client.py` — OpenRouter Decisions transport

Wire format (OpenRouter docs, `typesafe/jev-1.14`): `POST https://openrouter.ai/api/alpha/decisions`, body `{"model", "state", "questions"}`; response `{"id", "model", "provider", "answers": {<id>: {"type": "noul", "noul": <float>, "confidence": <float>}}, "usage": {...}}`; errors `{"error": {"code", "message"}}`; 400/401/402/403/404 are fatal, 429/502 retryable.

**Files:**
- Create: `search-service/worker/judge_client.py`
- Test: `search-service/tests/test_judge_unit.py` (append)

- [ ] **Step 1: Append the failing tests**

```python
# --- transport -------------------------------------------------------------

class _Resp:
    def __init__(self, status, body=None, text_body=False):
        self.status_code = status
        self._body = body
        self._text_body = text_body

    def json(self):
        if self._text_body:
            raise ValueError("not json")
        return self._body


@pytest.fixture
def client_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("JUDGE_MODEL", "typesafe/jev-1.14")
    from app.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr("worker.judge_client.time.sleep", lambda s: None)
    yield
    get_settings.cache_clear()


def _patch_post(monkeypatch, responses):
    calls = []

    def post(url, headers, json, timeout):
        calls.append({"url": url, "headers": headers, "json": json})
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr("worker.judge_client.requests.post", post)
    return calls


_OK = {"model": "typesafe/jev-1.14", "answers": {"title": {"type": "noul", "noul": 0.9}}}


class TestJudgeClient:
    def test_posts_model_state_questions_and_returns_body(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(200, _OK)])
        body = judge_client.ask({"document_text": "x"}, {"title": {"type": "noul"}})
        assert body == _OK
        assert calls[0]["url"] == "https://openrouter.ai/api/alpha/decisions"
        assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
        assert calls[0]["json"] == {"model": "typesafe/jev-1.14",
                                    "state": {"document_text": "x"},
                                    "questions": {"title": {"type": "noul"}}}

    def test_model_override(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "cloudflare/clef-flash"})])
        judge_client.ask({}, {}, model="cloudflare/clef-flash")
        assert calls[0]["json"]["model"] == "cloudflare/clef-flash"

    def test_dated_variant_of_the_pinned_model_is_accepted(self, client_env, monkeypatch):
        from worker import judge_client
        _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "typesafe/jev-1.14-20261014"})])
        assert judge_client.ask({}, {})["model"] == "typesafe/jev-1.14-20261014"

    def test_other_model_served_is_an_error(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "typesafe/jev-1.13"})])
        with pytest.raises(JudgeError, match="served"):
            judge_client.ask({}, {})

    def test_403_is_fatal_without_retry(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        calls = _patch_post(monkeypatch, [
            _Resp(403, {"error": {"code": 403, "message": "Workspace monthly budget exceeded"}})])
        with pytest.raises(JudgeError, match="HTTP 403: Workspace monthly budget exceeded"):
            judge_client.ask({}, {})
        assert len(calls) == 1

    def test_429_is_retried_once(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(429, {}), _Resp(200, _OK)])
        assert judge_client.ask({}, {}) == _OK
        assert len(calls) == 2

    def test_two_retryable_failures_give_up(self, client_env, monkeypatch):
        import requests
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [requests.ConnectionError("down"), _Resp(502, {})])
        with pytest.raises(JudgeError, match="HTTP 502"):
            judge_client.ask({}, {})

    def test_non_json_body_is_an_error(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [_Resp(200, text_body=True)])
        with pytest.raises(JudgeError, match="non-JSON"):
            judge_client.ask({}, {})

    def test_missing_key_is_unavailable(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        from app.config import get_settings
        get_settings.cache_clear()
        from worker import judge_client
        from worker.judge import JudgeUnavailable
        with pytest.raises(JudgeUnavailable):
            judge_client.ask({}, {})
        get_settings.cache_clear()
```

- [ ] **Step 2: Run to confirm failure**

```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -k JudgeClient -v
```
Expected: FAIL — `No module named 'worker.judge_client'`.

- [ ] **Step 3: Implement** `search-service/worker/judge_client.py`

```python
"""OpenRouter Decisions API transport for the metadata judge.

POST https://openrouter.ai/api/alpha/decisions on the WRI key the parser uses
(settings.openrouter_api_key). The endpoint is labelled alpha, so the response
is checked strictly: anything unexpected is a JudgeError (no verdict), never a
guess. Retryable (429/5xx/network): one retry after 2s. Anything else is fatal
for this call: a bad key or an exhausted budget repeats on retry.
"""
import time

import requests

from app.config import get_settings
from worker.judge import JudgeError, JudgeUnavailable
from worker.parsing.openrouter import _auth_header, _error_detail

API = "https://openrouter.ai/api/alpha/decisions"
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def _served_ok(served, model: str) -> bool:
    # OpenRouter may report the dated build (typesafe/jev-1.14-20261014).
    return isinstance(served, str) and (served == model or served.startswith(model + "-"))


def ask(state, questions: dict, model: str | None = None) -> dict:
    """One Decisions call. Returns the response body; raises JudgeError."""
    settings = get_settings()
    if not settings.openrouter_api_key.get_secret_value():
        raise JudgeUnavailable("OPENROUTER_API_KEY not set")
    model = model or settings.judge_model
    payload = {"model": model, "state": state, "questions": questions}
    last = "no attempt made"
    for attempt in range(2):
        try:
            r = requests.post(API, headers={"Authorization": _auth_header(settings)},
                              json=payload, timeout=settings.judge_timeout_s)
        except requests.RequestException as exc:
            last = f"network error: {type(exc).__name__}"
        else:
            if r.status_code == 200:
                break
            detail = _error_detail(r)
            last = f"OpenRouter HTTP {r.status_code}" + (f": {detail}" if detail else "")
            if r.status_code not in RETRYABLE_STATUS:
                raise JudgeError(last)
        if attempt == 0:
            time.sleep(2)
    else:
        raise JudgeError(last)
    try:
        body = r.json()
    except ValueError as exc:
        raise JudgeError("HTTP 200 with a non-JSON body") from exc
    if not isinstance(body, dict):
        raise JudgeError("HTTP 200 with a non-object body")
    if not _served_ok(body.get("model"), model):
        raise JudgeError(f"OpenRouter served {body.get('model')!r}, not {model!r}")
    return body
```

- [ ] **Step 4: Run tests**

```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -v
```
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/judge_client.py search-service/tests/test_judge_unit.py
```
```bash
git commit -m "feat(judge): OpenRouter Decisions transport with strict response checks" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 5: The `judge` stage

**Files:**
- Create: `search-service/worker/stages/judge.py`
- Modify: `search-service/worker/stages/__init__.py:9` and `:28`
- Modify: `search-service/tests/test_worker_pipeline.py` (autouse stub; lines 354 and 474)
- Test: `search-service/tests/test_worker_stages.py` (append `TestJudgeStage`)

- [ ] **Step 1: Append the failing stage tests** to `search-service/tests/test_worker_stages.py`

```python
# ---------------------------------------------------------------------------
# --- judge stage ---
# ---------------------------------------------------------------------------

_JUDGE_FIELDS = {
    "title": "Business Air Travel and Climate",
    "title_en": "Business Air Travel and Climate",
    "authors": "Hernandez, Mindy; Xu, Shengyin",
    "doi": "10.46830/wriwp.20.00148",
    "year_published": 2021,
    "article_type": "Working Paper",
    "wri_primary_office": "WRI Global",
}


def _insert_judge_document(conn, *, external_id, status="needs_review",
                           extraction_confidence=1.0, metadata_source=None, text="Cover page text."):
    """A documents row with all seven extracted fields set (provenance 'llm'
    unless overridden) plus its document_texts row; returns the id."""
    ms = metadata_source if metadata_source is not None else {f: "llm" for f in _JUDGE_FIELDS}
    row = conn.execute(
        """INSERT INTO documents
               (external_id, s3_key, status, extraction_confidence, metadata_source,
                title, title_en, authors, doi, year_published, article_type, wri_primary_office)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (external_id, f"documents/{external_id}.pdf", status, extraction_confidence, Jsonb(ms),
         *_JUDGE_FIELDS.values()),
    ).fetchone()
    if text is not None:
        conn.execute(
            """INSERT INTO document_texts (document_id, full_text, char_count, page_boundaries)
               VALUES (%s, %s, %s, %s)""",
            (row[0], text, len(text), Jsonb([{"page": 1, "end_pos": len(text)}])),
        )
    conn.commit()
    return row[0]


def _fake_ask(ps=None, calls=None, served="typesafe/jev-1.14", raises=None):
    """Stand-in for worker.judge_client.ask: every asked field gets ps[field]
    (default 0.95)."""
    def ask(state, questions, model=None):
        if calls is not None:
            calls.append({"state": state, "questions": questions})
        if raises is not None:
            raise raises
        return {"model": served, "answers": {
            f: {"type": "noul", "noul": (ps or {}).get(f, 0.95)} for f in questions}}
    return ask


@pytest.fixture
def judge_env(monkeypatch):
    monkeypatch.setenv("JUDGE_THRESHOLD", "0.7")
    monkeypatch.setenv("JUDGE_AUTOPROMOTE", "true")
    monkeypatch.delenv("SEARCH_SERVICE_URL", raising=False)
    from app.config import get_settings
    get_settings.cache_clear()
    reindexed = []
    monkeypatch.setattr("worker.stages.judge._refresh_passage_context",
                        lambda external_id: reindexed.append(external_id))
    return reindexed


def _judge_state(db_url, doc_id):
    with psycopg.connect(db_url) as conn:
        doc = conn.execute("SELECT status, verified_by FROM documents WHERE id=%s",
                           (doc_id,)).fetchone()
        rows = conn.execute(
            """SELECT score, threshold, promoted, error, fields, model
               FROM metadata_judgments WHERE document_id=%s ORDER BY created_at""",
            (doc_id,)).fetchall()
        audits = conn.execute(
            """SELECT source, action, before, after FROM audit_log
               WHERE entity_id=%s AND source='judge'""", (doc_id,)).fetchall()
    return doc, rows, audits


class TestJudgeStage:

    def test_confident_doc_is_promoted_and_marked(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-pass")
        calls = []
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(calls=calls))

        from worker.stages.judge import run
        assert run(doc_id) is None

        doc, rows, audits = _judge_state(stages_test_db, doc_id)
        assert doc == ("searchable", "judge")
        assert len(rows) == 1
        score, threshold, promoted, error, fields, model = rows[0]
        assert float(score) == 0.95 and float(threshold) == 0.7 and promoted is True
        assert error is None and model == "typesafe/jev-1.14"
        assert fields["authors"] == {"value": "Hernandez, Mindy; Xu, Shengyin", "p": 0.95}
        assert len(audits) == 1
        assert audits[0][1] == "lifecycle"
        assert audits[0][2] == {"status": "needs_review"}
        assert audits[0][3]["status"] == "searchable" and audits[0][3]["score"] == 0.95
        assert judge_env == ["judge-pass"], "promotion refreshes the passage context"
        assert calls[0]["state"] == {"document_text": "Cover page text."}

    def test_one_weak_field_holds_the_doc(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-weak")
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(ps={"authors": 0.41}))

        from worker.stages.judge import run
        run(doc_id)

        doc, rows, audits = _judge_state(stages_test_db, doc_id)
        assert doc == ("needs_review", None)
        assert float(rows[0][0]) == 0.41 and rows[0][2] is False
        assert audits == [] and judge_env == []

    def test_score_equal_to_threshold_promotes(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-edge")
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(ps={"doi": 0.7}))

        from worker.stages.judge import run
        run(doc_id)

        assert _judge_state(stages_test_db, doc_id)[0][0] == "searchable"

    def test_autopromote_off_records_only(self, stages_test_db, monkeypatch, judge_env):
        monkeypatch.setenv("JUDGE_AUTOPROMOTE", "false")
        from app.config import get_settings
        get_settings.cache_clear()
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-off")
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask())

        from worker.stages.judge import run
        run(doc_id)

        doc, rows, _ = _judge_state(stages_test_db, doc_id)
        assert doc[0] == "needs_review"
        assert float(rows[0][0]) == 0.95 and rows[0][2] is False

    def test_trusted_fields_are_not_asked(self, stages_test_db, monkeypatch, judge_env):
        ms = {f: "llm" for f in _JUDGE_FIELDS} | {"authors": "human", "doi": "external"}
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-trusted", metadata_source=ms)
        calls = []
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(calls=calls))

        from worker.stages.judge import run
        run(doc_id)

        assert "authors" not in calls[0]["questions"] and "doi" not in calls[0]["questions"]
        fields = _judge_state(stages_test_db, doc_id)[1][0][4]
        assert fields["authors"] == {"skipped": "human"}
        assert fields["doi"] == {"skipped": "external"}

    def test_api_error_holds_and_records(self, stages_test_db, monkeypatch, judge_env):
        from worker.judge import JudgeError
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-err")
        monkeypatch.setattr("worker.judge_client.ask",
                            _fake_ask(raises=JudgeError("OpenRouter HTTP 403: budget")))

        from worker.stages.judge import run
        assert run(doc_id) is None, "a judge failure never fails the job"

        doc, rows, _ = _judge_state(stages_test_db, doc_id)
        assert doc[0] == "needs_review"
        assert rows[0][0] is None and rows[0][2] is False
        assert rows[0][3] == "OpenRouter HTTP 403: budget"

    def test_unavailable_writes_nothing(self, stages_test_db, monkeypatch, judge_env):
        from worker.judge import JudgeUnavailable
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-nokey")
        monkeypatch.setattr("worker.judge_client.ask",
                            _fake_ask(raises=JudgeUnavailable("OPENROUTER_API_KEY not set")))

        from worker.stages.judge import run
        run(doc_id)

        doc, rows, _ = _judge_state(stages_test_db, doc_id)
        assert doc[0] == "needs_review" and rows == []

    @pytest.mark.parametrize("status", ["searchable", "withdrawn", "processing"])
    def test_only_needs_review_is_judged(self, stages_test_db, monkeypatch, judge_env, status):
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id=f"judge-{status}", status=status)
        calls = []
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(calls=calls))

        from worker.stages.judge import run
        run(doc_id)

        doc, rows, _ = _judge_state(stages_test_db, doc_id)
        assert doc[0] == status and rows == [] and calls == []

    def test_poor_parse_is_left_for_a_person(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            doc_id = _insert_judge_document(conn, external_id="judge-lowconf",
                                            extraction_confidence=0.5)
        calls = []
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(calls=calls))

        from worker.stages.judge import run
        run(doc_id)

        assert calls == [] and _judge_state(stages_test_db, doc_id)[1] == []

    def test_judge_is_the_last_stage(self):
        from worker.stages import STAGE_ORDER
        assert STAGE_ORDER[-2:] == ["publish", "judge"]
```

- [ ] **Step 2: Run to confirm failure**

```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k Judge -v
```
Expected: FAIL — `No module named 'worker.stages.judge'`.

- [ ] **Step 3: Implement** `search-service/worker/stages/judge.py`

```python
"""Stage: metadata judge — verify the extracted metadata; promote if it holds.

Runs after publish, for documents publish left at needs_review with a clean
parse (extraction_confidence >= 0.7: a poor parse is always left for a person;
publish already ends the pipeline for those). One OpenRouter Decisions call
asks a System One model one Noul per extracted field (worker/judge.py);
score = the weakest field's probability. At or above settings.judge_threshold
(and with judge_autopromote on) the document goes searchable with
verified_by='judge', audited as source='judge', and the search service's
passage context is refreshed exactly as a human promote does.

Every run appends a metadata_judgments row, including runs with no verdict
(error set). A missing key (JudgeUnavailable) records nothing. The judge only
ever promotes: it never fails the job, and a document it does not promote stays
at needs_review exactly as before.

Design: docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md
"""
import logging
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import get_pool
from worker import judge_client
from worker.judge import (
    FIELDS, JudgeError, JudgeUnavailable, build_questions, doc_score,
    parse_answers, weakest_field,
)
from worker.stages import stage
from worker.stages.parse import _office_vocabulary
from worker.stages.publish import _refresh_passage_context

logger = logging.getLogger(__name__)

MIN_EXTRACTION_CONFIDENCE = 0.7   # publish's gate; below it a person reviews

_DOC_SQL = """SELECT external_id, status, extraction_confidence, title, title_en,
                     authors, doi, year_published, article_type,
                     wri_primary_office, metadata_source
              FROM documents WHERE id = %s"""


@dataclass
class JudgeOutcome:
    external_id: str | None = None
    skipped: str | None = None     # why nothing was judged
    score: float | None = None
    weakest: str | None = None
    promoted: bool = False
    error: str | None = None
    fields: dict = field(default_factory=dict)


def judge_document(conn, document_id, *, autopromote: bool) -> JudgeOutcome:
    """Judge one document on `conn`; the caller owns commit/rollback."""
    settings = get_settings()
    row = conn.execute(_DOC_SQL, (document_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"document {document_id} not found")
    external_id, status, confidence = row[0], row[1], row[2]
    values = dict(zip(FIELDS, row[3:10]))
    provenance = row[10] or {}
    if status != "needs_review":
        return JudgeOutcome(external_id=external_id, skipped=f"status {status}")
    if confidence is None or float(confidence) < MIN_EXTRACTION_CONFIDENCE:
        return JudgeOutcome(external_id=external_id, skipped="low extraction confidence")
    text_row = conn.execute(
        "SELECT full_text FROM document_texts WHERE document_id = %s", (document_id,),
    ).fetchone()
    if not text_row or not (text_row[0] or "").strip():
        return JudgeOutcome(external_id=external_id, skipped="no text")

    questions, skipped = build_questions(values, provenance, _office_vocabulary(conn))
    fields = {f: {"skipped": source} for f, source in skipped.items()}
    model = settings.judge_model
    ps: dict[str, float] = {}
    if questions:
        try:
            body = judge_client.ask(
                {"document_text": text_row[0][: settings.judge_text_chars]}, questions)
            ps = parse_answers(body, list(questions))
            model = body["model"]
        except JudgeUnavailable as exc:
            return JudgeOutcome(external_id=external_id, skipped=str(exc))
        except JudgeError as exc:
            conn.execute(
                """INSERT INTO metadata_judgments
                       (document_id, model, fields, score, threshold, promoted, error)
                   VALUES (%s, %s, %s, NULL, %s, false, %s)""",
                (document_id, model, Jsonb(fields), settings.judge_threshold, str(exc)[:500]),
            )
            return JudgeOutcome(external_id=external_id, error=str(exc), fields=fields)

    for f, p in ps.items():
        fields[f] = {"value": values[f], "p": round(p, 4)}
    score = round(doc_score(ps), 4)
    promoted = False
    with conn.transaction():
        if autopromote and score >= settings.judge_threshold:
            cur = conn.execute(
                """UPDATE documents SET status = 'searchable', verified_by = 'judge',
                          updated_at = now()
                   WHERE id = %s AND status = 'needs_review'""", (document_id,))
            promoted = cur.rowcount == 1
        judgment_id = conn.execute(
            """INSERT INTO metadata_judgments
                   (document_id, model, fields, score, threshold, promoted)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (document_id, model, Jsonb(fields), score, settings.judge_threshold, promoted),
        ).fetchone()[0]
        if promoted:
            conn.execute(
                """INSERT INTO audit_log (source, action, entity_type, entity_id, before, after)
                   VALUES ('judge', 'lifecycle', 'document', %s, %s, %s)""",
                (document_id, Jsonb({"status": "needs_review"}),
                 Jsonb({"status": "searchable", "score": score, "model": model,
                        "judgment_id": str(judgment_id)})),
            )
    return JudgeOutcome(external_id=external_id, score=score, weakest=weakest_field(ps),
                        promoted=promoted, fields=fields)


@stage("judge")
def run(document_id):
    settings = get_settings()
    with get_pool().connection() as conn:
        outcome = judge_document(conn, document_id, autopromote=settings.judge_autopromote)
    if outcome.skipped:
        logger.info(f"{outcome.external_id}: judge skipped ({outcome.skipped})")
    elif outcome.error:
        logger.warning(f"{outcome.external_id}: judge gave no verdict ({outcome.error}); stays needs_review")
    elif outcome.promoted:
        logger.info(f"{outcome.external_id}: judge score {outcome.score} -> searchable (verified_by=judge)")
    else:
        logger.info(f"{outcome.external_id}: judge score {outcome.score} "
                    f"(weakest: {outcome.weakest}) -> stays needs_review")
    if outcome.promoted:
        _refresh_passage_context(outcome.external_id)
    return None
```

- [ ] **Step 4: Register the stage** in `search-service/worker/stages/__init__.py`

Line 9:
```python
STAGE_ORDER = ["parse", "language", "summarize", "classify", "embed", "publish", "judge"]
```
Line 28:
```python
        from worker.stages import parse, language, summarize, classify, embed, publish, judge  # noqa: F401
```

- [ ] **Step 5: Run the stage tests**

```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k Judge -v
```
Expected: all PASS.

- [ ] **Step 6: Keep pipeline tests hermetic and point them at the new last stage**

In `search-service/tests/test_worker_pipeline.py`, add after the imports (before the first helper):

```python
@pytest.fixture(autouse=True)
def _hermetic_judge(monkeypatch):
    """The judge stage calls OpenRouter's Decisions API; pipeline tests never
    leave the machine. JudgeUnavailable = 'not configured here': the stage
    records nothing and the job still ends done."""
    from worker.judge import JudgeUnavailable

    def _no_judge(*args, **kwargs):
        raise JudgeUnavailable("judge stubbed out in pipeline tests")
    monkeypatch.setattr("worker.judge_client.ask", _no_judge)
```

Line 346 comment and line 354:
```python
            # --- ingestion_jobs: exactly one job, status=done, stage=judge, attempts=0 ---
```
```python
            assert job_stage == "judge", f"Expected job stage='judge', got '{job_stage}'"
```
Line 474:
```python
            assert job[1] == "judge"
```

- [ ] **Step 7: Run the worker suites**

```bash
./venv/bin/python -m pytest tests/test_worker_stages.py tests/test_worker_pipeline.py tests/test_worker_queue.py -v
```
Expected: all PASS. (`test_high_density_doc_parks_at_needs_review` is unchanged and still passes: publish still parks.)

- [ ] **Step 8: Commit**

```bash
git add search-service/worker/stages/judge.py search-service/worker/stages/__init__.py search-service/tests/test_worker_stages.py search-service/tests/test_worker_pipeline.py
```
```bash
git commit -m "feat(judge): judge stage after publish promotes on a passing verdict" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 6: Backfill CLI `worker/judge_backlog.py`

Lives under `worker/` because the image copies only `app/` and `worker/` (`search-service/Dockerfile:48-49`); it runs inside the production worker container via ECS exec (Task 18).

**Files:**
- Create: `search-service/worker/judge_backlog.py`
- Test: `search-service/tests/test_worker_stages.py` (append `TestJudgeBacklog`)

- [ ] **Step 1: Append the failing tests** (documents are processed in `created_at` order, so the first inserted gets the first score)

```python
class TestJudgeBacklog:

    @staticmethod
    def _ask_by_order(scores):
        it = iter(scores)

        def ask(state, questions, model=None):
            p = next(it)
            return {"model": "typesafe/jev-1.14",
                    "answers": {f: {"type": "noul", "noul": p} for f in questions}}
        return ask

    def test_dry_run_reports_but_writes_nothing(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            passing = _insert_judge_document(conn, external_id="bl-pass")
            held = _insert_judge_document(conn, external_id="bl-held")
        monkeypatch.setattr("worker.judge_client.ask", self._ask_by_order([0.95, 0.3]))

        from worker.judge_backlog import judge_backlog
        counts = judge_backlog(apply=False)

        assert counts == {"promoted": 1, "held": 1}
        for doc_id in (passing, held):
            doc, rows, audits = _judge_state(stages_test_db, doc_id)
            assert doc[0] == "needs_review" and rows == [] and audits == []
        assert judge_env == [], "a dry run never triggers /reindex"

    def test_apply_promotes_and_reindexes_once(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            a = _insert_judge_document(conn, external_id="bl-a")
            b = _insert_judge_document(conn, external_id="bl-b")
            c = _insert_judge_document(conn, external_id="bl-c")
        monkeypatch.setattr("worker.judge_client.ask", self._ask_by_order([0.95, 0.9, 0.2]))

        from worker.judge_backlog import judge_backlog
        counts = judge_backlog(apply=True)

        assert counts == {"promoted": 2, "held": 1}
        assert _judge_state(stages_test_db, a)[0] == ("searchable", "judge")
        assert _judge_state(stages_test_db, b)[0] == ("searchable", "judge")
        assert _judge_state(stages_test_db, c)[0] == ("needs_review", None)
        assert len(judge_env) == 1, "one /reindex for the whole run"

    def test_ids_narrow_the_run(self, stages_test_db, monkeypatch, judge_env):
        with psycopg.connect(stages_test_db) as conn:
            a = _insert_judge_document(conn, external_id="bl-only")
            _insert_judge_document(conn, external_id="bl-other")
        calls = []
        monkeypatch.setattr("worker.judge_client.ask", _fake_ask(calls=calls))

        from worker.judge_backlog import judge_backlog
        counts = judge_backlog(apply=True, ids=[str(a)])

        assert counts == {"promoted": 1} and len(calls) == 1
```

- [ ] **Step 2: Run to confirm failure**

```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k Backlog -v
```
Expected: FAIL — `No module named 'worker.judge_backlog'`.

- [ ] **Step 3: Implement** `search-service/worker/judge_backlog.py`

```python
"""Run the metadata judge over every needs_review document, without re-ingesting.

Dry run by default: each document's statements execute inside a transaction
that is rolled back, so the output is what --apply would do, and nothing is
written (the same convention as scripts/mirror-qa-to-production.sh). --apply
commits per document and refreshes the search service's passage context once
at the end if anything was promoted.

Promotes regardless of JUDGE_AUTOPROMOTE: running --apply is the decision.
Threshold and model come from settings (judge_threshold, judge_model).

Run inside the worker container, where the WRI key and /reindex are reachable:
  python -m worker.judge_backlog                 # dry run
  python -m worker.judge_backlog --apply
  python -m worker.judge_backlog --apply --ids <uuid>,<uuid>
"""
import argparse
import logging
from collections import Counter

from app.db import get_pool
from worker.stages.judge import judge_document
from worker.stages.publish import _refresh_passage_context

logger = logging.getLogger(__name__)


def _verdict(outcome) -> str:
    if outcome.promoted:
        return "promoted"
    if outcome.skipped:
        return "skipped"
    if outcome.error:
        return "error"
    return "held"


def judge_backlog(apply: bool, ids: list[str] | None = None) -> Counter:
    if ids is not None and not ids:
        return Counter()
    sql = "SELECT id FROM documents WHERE status = 'needs_review'"
    params = None
    if ids is not None:
        sql += " AND id = ANY(%s::uuid[])"
        params = (ids,)
    sql += " ORDER BY created_at, external_id"
    with get_pool().connection() as conn:
        doc_ids = [r[0] for r in conn.execute(sql, params).fetchall()]

    counts: Counter = Counter()
    for doc_id in doc_ids:
        # The judge only promotes from a passing verdict, so a dry run's
        # "promoted" is exactly what --apply would promote.
        with get_pool().connection() as conn:
            with conn.transaction(force_rollback=not apply):
                outcome = judge_document(conn, doc_id, autopromote=True)
        verdict = _verdict(outcome)
        counts[verdict] += 1
        detail = outcome.skipped or outcome.error or f"score {outcome.score} weakest {outcome.weakest}"
        print(f"{'APPLY' if apply else 'DRY'} {verdict:<9} {outcome.external_id} {detail}", flush=True)

    if apply and counts["promoted"]:
        _refresh_passage_context("judge_backlog")
    print(f"{'APPLIED' if apply else 'DRY RUN'}: {dict(counts)} of {len(doc_ids)} needs_review documents",
          flush=True)
    return counts


def _build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    parser.add_argument(
        "--ids", type=lambda v: [s.strip() for s in v.split(",") if s.strip()], default=None,
        help="comma-separated document ids; omit for every needs_review document")
    return parser


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    args = _build_parser().parse_args()
    judge_backlog(apply=args.apply, ids=args.ids)
```

`Counter` compares equal to a dict with the same non-zero counts, so `counts == {"promoted": 1, "held": 1}` holds.

- [ ] **Step 4: Run tests**

```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k "Judge" -v
```
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/judge_backlog.py search-service/tests/test_worker_stages.py
```
```bash
git commit -m "feat(judge): backlog CLI, dry-run by default" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 7: Calibration module `worker/judge_calibrate.py`

Two subcommands. `collect` runs read-only against a deployed DB with WRI's key and writes one JSON line per judged document. `report` is offline: curve, per-field reliability, recommended threshold, backlog forecast, stop-rule verdict.

**Label rules** (spec §5.1): a field's judged value is what the LLM extracted — the last `system`/`update` audit value before the human promotion; failing that, the `before` value of the first human edit; failing that, the current value. A field is **wrong** if a human `update` at or before the promotion changed it to something different. `external` fields are excluded. Human audit rows use camelCase keys; system rows use column names.

**Files:**
- Create: `search-service/worker/judge_calibrate.py`
- Test: `search-service/tests/test_judge_calibrate.py`

- [ ] **Step 1: Write the failing tests** (`search-service/tests/test_judge_calibrate.py`)

```python
"""Calibration pure functions: label reconstruction, curve, recommendation."""
from datetime import datetime, timedelta, timezone

from worker.judge_calibrate import AuditRow, curve, field_reliability, recommend, reconstruct

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


def _extract(minutes, **after):
    return AuditRow("system", "update", _at(minutes), {k: None for k in after}, after)


def _edit(minutes, before, after):
    return AuditRow("human", "update", _at(minutes), before, after)


def _promote(minutes):
    return AuditRow("human", "lifecycle", _at(minutes),
                    {"status": "needs_review"}, {"status": "searchable"})


CURRENT = {"title": "T", "title_en": "T", "authors": "Hernandez, Mindy", "doi": None,
           "year_published": 2021, "article_type": "Working Paper", "wri_primary_office": "WRI Global"}


class TestReconstruct:
    def test_never_promoted_is_not_a_case(self):
        assert reconstruct(CURRENT, {}, [_extract(0, title="T")]) is None

    def test_untouched_llm_field_is_right(self):
        case = reconstruct(CURRENT, {"authors": "llm"},
                           [_extract(0, authors="Hernandez, Mindy"), _promote(10)])
        assert case["values"]["authors"] == "Hernandez, Mindy"
        assert case["wrong"]["authors"] is False

    def test_human_correction_before_promotion_is_wrong(self):
        case = reconstruct(CURRENT, {"authors": "human"}, [
            _extract(0, authors="Hernandez, M."),
            _edit(5, {"authors": "Hernandez, M."}, {"authors": "Hernandez, Mindy"}),
            _promote(10)])
        assert case["values"]["authors"] == "Hernandez, M."
        assert case["wrong"]["authors"] is True

    def test_camel_case_keys_map_to_columns(self):
        case = reconstruct(CURRENT, {"year_published": "human"}, [
            _extract(0, year_published=2020),
            _edit(5, {"yearPublished": 2020}, {"yearPublished": 2021}),
            _promote(10)])
        assert case["values"]["year_published"] == 2020
        assert case["wrong"]["year_published"] is True

    def test_empty_field_a_human_filled_is_wrong(self):
        case = reconstruct({**CURRENT, "doi": "10.1/x"}, {"doi": "human"}, [
            _edit(5, {"doi": None}, {"doi": "10.1/x"}), _promote(10)])
        assert case["values"]["doi"] is None
        assert case["wrong"]["doi"] is True

    def test_edit_to_the_same_value_is_not_wrong(self):
        case = reconstruct(CURRENT, {"title": "human"}, [
            _extract(0, title="T"), _edit(5, {"title": "T "}, {"title": "T"}), _promote(10)])
        assert case["wrong"]["title"] is False

    def test_edit_after_promotion_does_not_count(self):
        case = reconstruct(CURRENT, {"authors": "human"}, [
            _extract(0, authors="Hernandez, M."), _promote(10),
            _edit(20, {"authors": "Hernandez, M."}, {"authors": "Hernandez, Mindy"})])
        assert case["values"]["authors"] == "Hernandez, M."
        assert case["wrong"]["authors"] is False

    def test_external_fields_are_excluded(self):
        case = reconstruct(CURRENT, {"doi": "external"}, [_promote(10)])
        assert "doi" not in case["values"] and "doi" not in case["wrong"]


class TestCurve:
    CASES = [{"score": 0.95, "wrong": False}, {"score": 0.9, "wrong": True},
             {"score": 0.8, "wrong": False}, {"score": 0.4, "wrong": True},
             {"score": None, "wrong": False}]

    def test_clearance_and_error_per_threshold(self):
        rows = {r["t"]: r for r in curve(self.CASES, [0.5, 0.85, 0.99])}
        assert rows[0.5] == {"t": 0.5, "cleared": 3, "clearance": 0.75, "errors": 1,
                             "error_rate": 1 / 3}
        assert rows[0.85]["cleared"] == 2 and rows[0.85]["error_rate"] == 0.5
        assert rows[0.99]["cleared"] == 0 and rows[0.99]["error_rate"] is None

    def test_recommend_lowest_threshold_within_budget(self):
        rows = [{"t": 0.6, "cleared": 50, "error_rate": 0.2},
                {"t": 0.7, "cleared": 40, "error_rate": 0.09},
                {"t": 0.8, "cleared": 30, "error_rate": 0.05}]
        assert recommend(rows, budget=0.10, min_cleared=20)["t"] == 0.7

    def test_recommend_needs_enough_cleared(self):
        rows = [{"t": 0.9, "cleared": 5, "error_rate": 0.0}]
        assert recommend(rows, budget=0.10, min_cleared=20) is None


class TestFieldReliability:
    def test_buckets_by_probability(self):
        lines = [{"ps": {"authors": 0.95}, "wrong": {"authors": False}},
                 {"ps": {"authors": 0.92}, "wrong": {"authors": True}},
                 {"ps": {"authors": 0.15}, "wrong": {"authors": True}}]
        rel = field_reliability(lines)
        assert rel["authors"]["0.9-1.0"] == {"n": 2, "wrong": 1}
        assert rel["authors"]["0.1-0.2"] == {"n": 1, "wrong": 1}
```

- [ ] **Step 2: Run to confirm failure**

```bash
./venv/bin/python -m pytest tests/test_judge_calibrate.py -v
```
Expected: FAIL — `No module named 'worker.judge_calibrate'`.

- [ ] **Step 3: Implement** `search-service/worker/judge_calibrate.py`

```python
"""Calibrate the metadata judge on human-reviewed production documents.

collect  Read-only against a deployed database, with WRI's OpenRouter key.
         Judges (a) every document a person promoted needs_review -> searchable,
         against what the LLM had extracted, labelled by what the person then
         corrected, and (b) the current needs_review backlog. Writes one JSON
         line per (document, model); re-running resumes where it stopped.

report   Offline. Reads that JSONL and writes <out>.json and <out>.md: the
         threshold curve, per-field reliability, the recommended threshold (the
         lowest with doc-level error <= the budget) and the backlog forecast,
         with the spec's stop rule applied.

  ./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production \\
      bash -c 'cd search-service && ./venv/bin/python -m worker.judge_calibrate collect \\
      --models typesafe/jev-1.14,cloudflare/clef-flash --out ../evaluation/judge/collect.jsonl'
  cd search-service && ./venv/bin/python -m worker.judge_calibrate report \\
      ../evaluation/judge/collect.jsonl --out ../evaluation/judge/calibration-<date>

Spec: docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md §5
"""
import argparse
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from worker.judge import FIELDS, JudgeError, build_questions, doc_score, parse_answers

logger = logging.getLogger(__name__)

# Admin edits audit camelCase keys (documentsAdmin.updateDocumentFields).
SNAKE_TO_CAMEL = {"title": "title", "title_en": "titleEn", "authors": "authors", "doi": "doi",
                  "year_published": "yearPublished", "article_type": "articleType",
                  "wri_primary_office": "wriPrimaryOffice"}
ERROR_BUDGET = 0.10
MIN_CLEARED = 20                 # never recommend a threshold resting on a handful of docs
MIN_BACKLOG_CLEARANCE = 0.20     # spec §5.2 stop rule
MIN_WRONG_DOCS = 30              # spec §5.1: fewer means the labelled set is too thin


@dataclass
class AuditRow:
    source: str
    action: str
    at: datetime
    before: dict | None
    after: dict | None


def _norm(value):
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def reconstruct(current: dict, provenance: dict, audit: list[AuditRow]) -> dict | None:
    """-> {"values": {field: LLM value}, "wrong": {field: bool}}; None if never promoted."""
    promos = [r.at for r in audit
              if r.source == "human" and r.action == "lifecycle"
              and (r.before or {}).get("status") == "needs_review"
              and (r.after or {}).get("status") == "searchable"]
    if not promos:
        return None
    promo_at = min(promos)
    rows = sorted(audit, key=lambda r: r.at)
    values, wrong = {}, {}
    for f in FIELDS:
        if provenance.get(f) == "external":
            continue
        camel = SNAKE_TO_CAMEL[f]
        extracted = [r.after[f] for r in rows
                     if r.source == "system" and r.action == "update"
                     and r.at < promo_at and f in (r.after or {})]
        edits = [r for r in rows if r.source == "human" and r.action == "update"
                 and camel in (r.after or {})]
        before_promo = [r for r in edits if r.at <= promo_at]
        if extracted:
            llm = extracted[-1]
        elif edits:
            llm = (edits[0].before or {}).get(camel)
        else:
            llm = current.get(f)
        values[f] = llm
        wrong[f] = bool(before_promo) and _norm(before_promo[-1].after[camel]) != _norm(llm)
    return {"values": values, "wrong": wrong}


def curve(cases: list[dict], thresholds) -> list[dict]:
    """cases: {"score": float|None, "wrong": bool}. None scores count in the
    denominator of nothing (no verdict = not cleared, not judged)."""
    judged = [c for c in cases if c["score"] is not None]
    rows = []
    for t in thresholds:
        cleared = [c for c in judged if c["score"] >= t]
        errors = sum(1 for c in cleared if c["wrong"])
        rows.append({"t": t, "cleared": len(cleared),
                     "clearance": len(cleared) / len(judged) if judged else 0.0,
                     "errors": errors,
                     "error_rate": errors / len(cleared) if cleared else None})
    return rows


def recommend(rows: list[dict], budget: float = ERROR_BUDGET,
              min_cleared: int = MIN_CLEARED) -> dict | None:
    for row in sorted(rows, key=lambda r: r["t"]):
        if row["cleared"] >= min_cleared and row["error_rate"] is not None \
                and row["error_rate"] <= budget:
            return row
    return None


def field_reliability(lines: list[dict]) -> dict:
    """field -> probability bucket -> {"n", "wrong"}."""
    out: dict = {}
    for line in lines:
        for f, p in line["ps"].items():
            lo = min(int(p * 10), 9) / 10
            bucket = f"{lo:.1f}-{lo + 0.1:.1f}"
            cell = out.setdefault(f, {}).setdefault(bucket, {"n": 0, "wrong": 0})
            cell["n"] += 1
            cell["wrong"] += 1 if line["wrong"].get(f) else 0
    return out


# --- collect (DB + network) -------------------------------------------------

_DOC_SQL = """SELECT title, title_en, authors, doi, year_published, article_type,
                     wri_primary_office, metadata_source,
                     (SELECT full_text FROM document_texts t WHERE t.document_id = d.id)
              FROM documents d WHERE id = %s"""


def _done_keys(out: Path) -> set:
    if not out.exists():
        return set()
    keys = set()
    for raw in out.read_text().splitlines():
        line = json.loads(raw)
        keys.add((line["set"], line["document_id"], line["model"]))
    return keys


def _judge(state, questions, model):
    from worker import judge_client
    try:
        body = judge_client.ask(state, questions, model=model)
        ps = parse_answers(body, list(questions))
        return {"ps": ps, "score": doc_score(ps), "served": body["model"], "error": None}
    except JudgeError as exc:
        return {"ps": {}, "score": None, "served": None, "error": str(exc)[:300]}


def collect(models: list[str], out: Path) -> None:
    from app.config import get_settings
    from app.db import get_pool
    from worker.stages.parse import _office_vocabulary

    settings = get_settings()
    done = _done_keys(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with get_pool().connection() as conn, out.open("a") as fh:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        vocab = _office_vocabulary(conn)
        calibration_ids = [r[0] for r in conn.execute(
            """SELECT DISTINCT entity_id FROM audit_log
               WHERE source = 'human' AND action = 'lifecycle' AND entity_type = 'document'
                 AND before->>'status' = 'needs_review' AND after->>'status' = 'searchable'
               ORDER BY entity_id""").fetchall()]
        backlog_ids = [r[0] for r in conn.execute(
            """SELECT id FROM documents
               WHERE status = 'needs_review' AND COALESCE(extraction_confidence, 0) >= 0.7
               ORDER BY created_at""").fetchall()]
        logger.info("calibration set %d docs, backlog %d docs, models %s",
                    len(calibration_ids), len(backlog_ids), models)

        for set_name, ids in (("calibration", calibration_ids), ("backlog", backlog_ids)):
            for doc_id in ids:
                row = conn.execute(_DOC_SQL, (doc_id,)).fetchone()
                if row is None or not (row[8] or "").strip():
                    continue
                current = dict(zip(FIELDS, row[:7]))
                provenance = row[7] or {}
                if set_name == "calibration":
                    audit = [AuditRow(*r) for r in conn.execute(
                        """SELECT source, action, at, before, after FROM audit_log
                           WHERE entity_type = 'document' AND entity_id = %s""",
                        (doc_id,)).fetchall()]
                    case = reconstruct(current, provenance, audit)
                    if case is None:
                        continue
                    # Judge exactly the fields that were LLM output at review time.
                    questions, _ = build_questions(case["values"], {}, vocab)
                    questions = {f: q for f, q in questions.items() if f in case["values"]}
                    wrong = case["wrong"]
                else:
                    questions, _ = build_questions(current, provenance, vocab)
                    wrong = {}
                state = {"document_text": row[8][: settings.judge_text_chars]}
                for model in models:
                    if (set_name, str(doc_id), model) in done:
                        continue
                    result = _judge(state, questions, model) if questions else \
                        {"ps": {}, "score": 1.0, "served": model, "error": None}
                    fh.write(json.dumps({
                        "set": set_name, "document_id": str(doc_id), "model": model,
                        **result, "wrong": wrong, "doc_wrong": any(wrong.values()),
                    }) + "\n")
                    fh.flush()


# --- report (offline) -------------------------------------------------------

def report(jsonl: Path, out_prefix: Path) -> dict:
    lines = [json.loads(raw) for raw in jsonl.read_text().splitlines()]
    thresholds = [round(0.5 + i * 0.01, 2) for i in range(50)]
    result = {"error_budget": ERROR_BUDGET, "min_cleared": MIN_CLEARED, "models": {}}
    for model in sorted({line["model"] for line in lines}):
        cal = [line for line in lines if line["model"] == model and line["set"] == "calibration"]
        backlog = [line for line in lines if line["model"] == model and line["set"] == "backlog"]
        cases = [{"score": line["score"], "wrong": line["doc_wrong"]} for line in cal]
        rows = curve(cases, thresholds)
        rec = recommend(rows)
        judged_backlog = [line for line in backlog if line["score"] is not None]
        forecast = None
        if rec:
            cleared = sum(1 for line in judged_backlog if line["score"] >= rec["t"])
            forecast = {"threshold": rec["t"], "would_promote": cleared,
                        "backlog_judged": len(judged_backlog),
                        "clearance": cleared / len(judged_backlog) if judged_backlog else 0.0}
        wrong_docs = sum(1 for c in cases if c["wrong"])
        result["models"][model] = {
            "calibration_docs": len(cal),
            "calibration_errors": sum(1 for line in cal if line["error"]),
            "wrong_docs": wrong_docs,
            "enough_labels": wrong_docs >= MIN_WRONG_DOCS,
            "curve": rows,
            "recommended": rec,
            "field_reliability": field_reliability([line for line in cal if line["ps"]]),
            "backlog_errors": sum(1 for line in backlog if line["error"]),
            "forecast": forecast,
            "passes_stop_rule": bool(forecast and forecast["clearance"] >= MIN_BACKLOG_CLEARANCE),
        }
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    Path(f"{out_prefix}.json").write_text(json.dumps(result, indent=2) + "\n")
    Path(f"{out_prefix}.md").write_text(_markdown(result))
    return result


def _pct(x):
    return "—" if x is None else f"{x * 100:.1f}%"


def _markdown(result: dict) -> str:
    out = ["# Metadata judge calibration", "",
           f"Error budget {_pct(result['error_budget'])} of promoted documents with at least "
           f"one wrong extracted field; a threshold needs >= {result['min_cleared']} cleared "
           "calibration documents to be recommended.", ""]
    for model, m in result["models"].items():
        rec, fc = m["recommended"], m["forecast"]
        out += [f"## {model}", "",
                f"- Calibration documents: {m['calibration_docs']} "
                f"({m['wrong_docs']} with a human correction; no verdict on {m['calibration_errors']})",
                f"- Enough labels (>= {MIN_WRONG_DOCS} wrong docs): {'yes' if m['enough_labels'] else 'NO'}",
                f"- Recommended threshold: {rec['t'] if rec else 'none meets the budget'}"
                + (f" (clears {_pct(rec['clearance'])}, error {_pct(rec['error_rate'])})" if rec else ""),
                f"- Backlog forecast: {fc['would_promote']} of {fc['backlog_judged']} "
                f"({_pct(fc['clearance'])})" if fc else "- Backlog forecast: —",
                f"- Stop rule (>= {_pct(MIN_BACKLOG_CLEARANCE)} of backlog): "
                f"{'PASS' if m['passes_stop_rule'] else 'FAIL'}", "",
                "| T | cleared | clearance | errors | error rate |", "|---|---|---|---|---|"]
        for row in m["curve"]:
            if round(row["t"] * 100) % 5 == 0:
                out.append(f"| {row['t']:.2f} | {row['cleared']} | {_pct(row['clearance'])} "
                           f"| {row['errors']} | {_pct(row['error_rate'])} |")
        out += ["", "| field | bucket | n | wrong |", "|---|---|---|---|"]
        for f, buckets in sorted(m["field_reliability"].items()):
            for bucket, cell in sorted(buckets.items()):
                out.append(f"| {f} | {bucket} | {cell['n']} | {cell['wrong']} |")
        out.append("")
    return "\n".join(out) + "\n"


def _build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--models", required=True, type=lambda v: [m.strip() for m in v.split(",") if m.strip()])
    c.add_argument("--out", required=True, type=Path)
    r = sub.add_parser("report")
    r.add_argument("jsonl", type=Path)
    r.add_argument("--out", required=True, type=Path)
    return parser


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    args = _build_parser().parse_args()
    if args.cmd == "collect":
        collect(args.models, args.out)
    else:
        summary = report(args.jsonl, args.out)
        for model, m in summary["models"].items():
            print(model, "recommended:", m["recommended"], "forecast:", m["forecast"],
                  "stop rule:", "PASS" if m["passes_stop_rule"] else "FAIL")
```

- [ ] **Step 4: Run tests**

```bash
./venv/bin/python -m pytest tests/test_judge_calibrate.py -v
```
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/judge_calibrate.py search-service/tests/test_judge_calibrate.py
```
```bash
git commit -m "feat(judge): calibration collect/report with label reconstruction" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 8: `scripts/with-worker-key.sh`

Calibration runs before the code ships, so it runs locally. The key is WRI's, in the worker's task definition environment (`OPENROUTER_API_KEY`); this exports it without printing it, the same way `with-remote-env.sh` handles `DB_PASSWORD`.

**Files:**
- Create: `scripts/with-worker-key.sh`

- [ ] **Step 1: Write the script**

```bash
#!/usr/bin/env bash
#
# Run a command with an environment's ingestion-worker OPENROUTER_API_KEY
# (WRI's org key) exported. The key is read from the worker's ECS task
# definition and never printed.
#
#   ./scripts/with-worker-key.sh production <command> [args...]
#
# Compose with with-remote-env.sh for DB access as well:
#   ./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production <command>
#
# Requires: aws CLI with a valid session (aws login --region us-east-2).
set -euo pipefail

REGION="${AWS_REGION:-us-east-2}"

[ $# -ge 2 ] || { echo "Usage: $0 <qa|production> <command> [args...]" >&2; exit 2; }
ENVIRONMENT="$1"; shift
case "$ENVIRONMENT" in
  qa|production) ;;
  *) echo "Unknown environment '$ENVIRONMENT'." >&2; exit 2 ;;
esac

FAMILY="askwri-app-${ENVIRONMENT}-ingestion-worker"
OPENROUTER_API_KEY=$(aws ecs describe-task-definition \
  --task-definition "$FAMILY" --region "$REGION" \
  --query "taskDefinition.containerDefinitions[].environment[?name=='OPENROUTER_API_KEY'].value | [] | [0]" \
  --output text)
if [ -z "$OPENROUTER_API_KEY" ] || [ "$OPENROUTER_API_KEY" = "None" ]; then
  echo "$FAMILY has no OPENROUTER_API_KEY" >&2
  exit 1
fi
export OPENROUTER_API_KEY
echo "→ OPENROUTER_API_KEY from $FAMILY" >&2
exec "$@"
```

- [ ] **Step 2: Make it executable and smoke-test without revealing the key**

```bash
chmod +x scripts/with-worker-key.sh
```
```bash
./scripts/with-worker-key.sh production bash -c 'test -n "$OPENROUTER_API_KEY" && echo key-present'
```
Expected: `→ OPENROUTER_API_KEY from askwri-app-production-ingestion-worker` then `key-present`.

- [ ] **Step 3: Commit**

```bash
git add scripts/with-worker-key.sh
```
```bash
git commit -m "chore(scripts): with-worker-key.sh exports the worker's OpenRouter key" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 9: Run calibration and set the threshold (GATE)

**Files:**
- Create: `evaluation/judge/collect-2026-12-08.jsonl`, `evaluation/judge/calibration-2026-12-08.{json,md}`
- Modify: `search-service/app/config.py` (`judge_threshold`, possibly `judge_model`)

- [ ] **Step 1: Confirm the alternative model exists on OpenRouter**

```bash
curl -s https://openrouter.ai/api/v1/models/cloudflare/clef-flash/endpoints -o /private/tmp/claude-501/s/000384246945/scratchpad/clef.json
```
```bash
jq -r '.data.architecture.output_modalities, (.data.endpoints | length)' /private/tmp/claude-501/s/000384246945/scratchpad/clef.json
```
Expected: `["decisions"]` and `>= 1`. If not, pick another decision model from the Decisions docs (`inception/mercury-decide`, `liquid/d1.2`), checked the same way, or calibrate Jev alone.

- [ ] **Step 2: Smoke-run collect on production, read-only** (`aws login` first if the session expired)

```bash
./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production bash -c 'cd search-service && ./venv/bin/python -m worker.judge_calibrate collect --models typesafe/jev-1.14,cloudflare/clef-flash --out ../evaluation/judge/collect-2026-12-08.jsonl'
```
Expected log line `calibration set ~140 docs, backlog ~490 docs`. It takes roughly 20-40 minutes (about 1,260 calls); it resumes if interrupted — re-run the same command. Any `"error"` field mentioning HTTP 402/403 means the OpenRouter budget is exhausted: stop and tell the user.

- [ ] **Step 3: Report**

```bash
cd search-service
```
```bash
./venv/bin/python -m worker.judge_calibrate report ../evaluation/judge/collect-2026-12-08.jsonl --out ../evaluation/judge/calibration-2026-12-08
```

- [ ] **Step 4: GATE — read `evaluation/judge/calibration-2026-12-08.md` and decide**

- If **no model** has a recommended threshold with `Stop rule: PASS`: **stop**. Report the curve to the user; nothing ships (spec §5.2).
- If the best model's `Enough labels` is **NO** (< 30 docs with a correction): **stop** and tell the user. The spec's augmentation (re-extract on `external`-gold documents) needs its own task, written then.
- Otherwise choose the model with the higher clearance at its recommended threshold.

Show the user the report's headline numbers (model, threshold, clearance, error rate, backlog forecast) and get their go-ahead before Step 5.

- [ ] **Step 5: Set the calibrated values** in `search-service/app/config.py`

```python
    judge_model: str = "<chosen model id>"
    judge_threshold: float = <recommended t>   # evaluation/judge/calibration-2026-12-08.md
```

- [ ] **Step 6: Run the judge tests** (they pin `JUDGE_THRESHOLD=0.7` themselves, so they must still pass)

```bash
./venv/bin/python -m pytest tests/test_judge_unit.py tests/test_judge_calibrate.py tests/test_worker_stages.py -k "Judge or judge" -v
```

- [ ] **Step 7: Commit**

```bash
git add evaluation/judge search-service/app/config.py
```
```bash
git commit -m "eval(judge): calibrate on production's human-reviewed docs; set threshold" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 9a: Redact PII from judge prompts (found by the Task 9 gate)

The 2026-12-08 collection hit OpenRouter's Sensitive Info Guardrail: 46 of the 140
calibration documents and 30 of the backlog documents attempted were rejected with
`403 Request blocked by content filter: [EMAIL|PHONE|CREDIT_CARD|IP_ADDRESS]`. The
guardrail is account-wide and blocks in the request path, so those documents would be
unjudgeable in the shipped pipeline too, not just in calibration. Redacting the spans
from the prompt before sending fixes both, and keeps PII out of the request: nothing
the judge decides (title, authors, DOI, year, type, office) lives in an email address,
an IP, an SSN or a card-like digit run.

This is a deliberate departure from the documented state (`first 12,000 characters of
full_text`, spec §3.3): the state is still that window, with PII spans replaced by
`[REDACTED]`.

Phone numbers are NOT redacted in this task: the detectors overlap (a phone pattern
greedy enough to pass OpenRouter also eats years and page ranges), so the probe in
Step 5 measures what is left and a follow-up task adds only what is still needed.

**Files:**
- Modify: `search-service/worker/judge.py` (patterns + `redact_pii`)
- Modify: `search-service/worker/stages/judge.py` (build the state through it)
- Modify: `search-service/worker/judge_calibrate.py` (build the state through it)
- Test: `search-service/tests/test_judge_unit.py`

- [ ] **Step 1: Write the failing tests** (append to `search-service/tests/test_judge_unit.py`)

```python
class TestRedactPii:
    def test_hides_an_email(self):
        assert redact_pii("Contact: a.b@wri.org for details") == "Contact: [REDACTED] for details"

    def test_hides_an_ip_address(self):
        assert redact_pii("server 10.0.0.12 answered") == "server [REDACTED] answered"

    def test_hides_an_ssn_shaped_run(self):
        assert redact_pii("id 123-45-6789 on file") == "id [REDACTED] on file"

    @pytest.mark.parametrize("card", ["4111111111111111", "4111 1111 1111 1111", "4111-1111-1111-1111"])
    def test_hides_a_card_like_run(self, card):
        assert redact_pii(f"card {card} end") == "card [REDACTED] end"

    def test_keeps_metadata_the_judge_reads(self):
        text = ("Business Air Travel and Climate (2021). DOI 10.46830/wriwp.20.00148. "
                "Hernandez, Mindy; Xu, Shengyin. Pages 2019, 2020, 2021 are cited.")
        assert redact_pii(text) == text
```

Add `redact_pii` to the module's imports at the top of the test file.

- [ ] **Step 2: Run to confirm failure**

```bash
cd search-service
```
```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -k RedactPii -v
```
Expected: FAIL — `ImportError: cannot import name 'redact_pii'`.

- [ ] **Step 3: Implement in `search-service/worker/judge.py`** (after `TRUSTED_SOURCES`)

```python
# OpenRouter's Sensitive Info Guardrail blocks (403) any request whose state carries
# an email, phone, card-like digit run or IP address. None of those spans matter to a
# metadata verdict, so they are replaced before the call.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# 13-19 digits, with optional single spaces/hyphens: card numbers, and long ids.
_CARD_RE = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def redact_pii(text: str) -> str:
    """Replace the spans the guardrail blocks. Metadata the judge reads survives:
    a DOI's periods, years, page ranges and author lists are left untouched."""
    for pattern in (_EMAIL_RE, _IP_RE, _SSN_RE, _CARD_RE):
        text = pattern.sub("[REDACTED]", text)
    return text
```

Add `import re` to the module's imports (it has none today).

- [ ] **Step 4: Use it where the state is built**

`search-service/worker/stages/judge.py`:

```python
            body = judge_client.ask(
                {"document_text": redact_pii(text_row[0][: settings.judge_text_chars])}, questions)
```

`search-service/worker/judge_calibrate.py`:

```python
                state = {"document_text": redact_pii(row[8][: settings.judge_text_chars])}
```

Both import `redact_pii` from `worker.judge`.

- [ ] **Step 5: Probe the documents that were blocked, against production (read-only)**

Write a scratch script (NOT committed) under
`.superpowers/sdd/2026-12-08-metadata-judge-autopromote/probe.py` that, for up to 8
document ids whose recorded error mentions `content filter`:
reads `document_texts.full_text` with `SET TRANSACTION READ ONLY`, builds the same
state the stage would (redacted, same window), sends ONE Decisions call with
`typesafe/jev-1.14`, and prints only `<uuid> ok` or `<uuid> error <label>` — never
document text, never the key.

```bash
./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production bash -c 'cd search-service && ./venv/bin/python ../.superpowers/sdd/2026-12-08-metadata-judge-autopromote/probe.py'
```

Expected: every probed document returns `ok`. If any still returns `error [PHONE]`,
report it — do not add a phone pattern on a guess.

- [ ] **Step 6: Run the tests**

```bash
./venv/bin/python -m pytest tests/test_judge_unit.py -v
```
Expected: all PASS, including the new `TestRedactPii`.

- [ ] **Step 7: Commit**

```bash
git add search-service/worker/judge.py search-service/worker/stages/judge.py search-service/worker/judge_calibrate.py search-service/tests/test_judge_unit.py
```
```bash
git commit -m "fix(judge): redact PII from the judge's state, the OpenRouter guardrail blocks it" -m "Pi-Session: 01a254b7-dc64-7531-b421-747e7482e9af"
```

---

### Task 9b: Narrow the judge to the fields it can verify, and set the shipped settings

The 2026-12-08 collection (`evaluation/judge/calibration-baseline-2026-12-08.md`) shows
the per-field reality: `doi` separates almost perfectly (mean p 0.01 when a human corrected
it, 0.97 when not), `title`/`title_en` nearly as well, while `wri_primary_office` barely
separates (0.33 vs 0.58), `article_type` and `authors`/`year_published` separate weakly.
With all seven fields in the score, no threshold clears 20% of the calibration set inside
the 10% error budget for either model (best: clef-flash 22.7% at T=0.70).

**Decision (user, 2026-12-08):** ship the narrow judge. It asks `title`, `title_en`,
`authors`, `doi` and records the other three as not judged. At T=0.70 with
`cloudflare/clef-flash` that is 7% of promoted documents with a wrong judged field and
57% of the backlog promoted (293 of 517); dropping `authors` too would be 2% and 64%.
The 10% error budget now applies to the judged fields; `year_published`,
`article_type` and `wri_primary_office` are unchecked by design and are what the
spot-check list exists for.

**Files:**
- Modify: `search-service/worker/judge.py` (`JUDGE_FIELDS`, `NOT_JUDGED`, `build_questions`)
- Modify: `search-service/worker/judge_calibrate.py` (label set follows the judged fields)
- Modify: `search-service/app/config.py` (`judge_model`, `judge_threshold`)
- Test: `search-service/tests/test_judge_unit.py`, `search-service/tests/test_judge_calibrate.py`

- [ ] **Step 1: Scope constants in `worker/judge.py`** (after `FIELDS`)

```python
# The fields the judge asks about. The rest are recorded as not judged: they are
# classifications the model cannot verify from 12k characters (office ~78% accurate
# in the October System One research), and they are what the spot-check list is for.
JUDGE_FIELDS = ["title", "title_en", "authors", "doi"]
NOT_JUDGED = [f for f in FIELDS if f not in JUDGE_FIELDS]
```

- [ ] **Step 2: Skip them in `build_questions`** — replace the loop head and trust check in
`build_questions` so a not-judged field is skipped before the trust check, and
`parse_answers`'s caller is unchanged:

```python
    for f in FIELDS:
        if f in NOT_JUDGED:
            skipped[f] = "not judged"
            continue
        source = (provenance or {}).get(f)
        if source in TRUSTED_SOURCES:
            skipped[f] = source
            continue
```

- [ ] **Step 3: Tests** (append to `tests/test_judge_unit.py`)

```python
class TestJudgedScope:
    def test_only_the_four_verifiable_fields_are_asked(self):
        questions, skipped = build_questions(_VALUES, {}, None)
        assert list(questions) == ["title", "title_en", "authors", "doi"]
        assert skipped == {"year_published": "not judged", "article_type": "not judged",
                           "wri_primary_office": "not judged"}

    def test_fetched_fields_keep_their_provenance_reason(self):
        _, skipped = build_questions(_VALUES, {"doi": "human"}, None)
        assert skipped["doi"] == "human"
```

- [ ] **Step 4: Calibration labels follow the judged fields** — in
`worker/judge_calibrate.py`, `reconstruct` returns `wrong` for every field in `FIELDS`,
and `collect` writes `doc_wrong = any(wrong.values())`, which would score unjudged fields
against the budget. Import `JUDGE_FIELDS` and, in `collect`, restrict the labels to the
fields actually asked:

```python
                    wrong = {f: v for f, v in case["wrong"].items() if f in questions}
```

and in `report`, leave `field_reliability` as it is (it already only sees judged fields).
Add a test asserting a document whose only correction is `article_type` is not counted as
wrong.

- [ ] **Step 5: Ship settings** in `search-service/app/config.py`

```python
    judge_model: str = "cloudflare/clef-flash"   # calibrated: evaluation/judge/calibration-2026-12-08.md
    judge_threshold: float = 0.7                 # calibrated: same report
```

- [ ] **Step 6: Run the tests**

```bash
cd search-service
```
```bash
./venv/bin/python -m pytest tests/test_judge_unit.py tests/test_judge_calibrate.py -v
```
```bash
./venv/bin/python -m pytest tests/test_worker_stages.py -k Judge -v
```
Expected: all PASS. The stage tests pin `JUDGE_THRESHOLD=0.7` and do not care which fields
are asked, but `test_trusted_fields_are_not_asked` must still see two skipped reasons.

- [ ] **Step 7: Commit**

```bash
git add search-service/worker/judge.py search-service/worker/judge_calibrate.py search-service/app/config.py search-service/tests/test_judge_unit.py search-service/tests/test_judge_calibrate.py
```
```bash
git commit -m "feat(judge): judge only the fields the model can verify; ship clef-flash at 0.7" -m "Pi-Session: 01a254b7-dc64-7531-b421-747e7482e9af"
```

---

### Task 9c: Re-collect and record the shipped configuration's numbers

- [ ] **Step 1: Fresh collection** (the old file's scores were measured on seven fields and
without redaction; do not mix them)

```bash
./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production bash -c 'cd search-service && ./venv/bin/python -m worker.judge_calibrate collect --models cloudflare/clef-flash --out ../evaluation/judge/collect-2026-12-08-final.jsonl'
```
Expected: `calibration set 140 docs, backlog 517 docs` (counts move as production ingests).
Takes 10-20 minutes. A 402/403 *budget* error means stop; a `content filter` error means the
redaction missed a span — report it, do not rerun blindly.

- [ ] **Step 2: Report and check**

```bash
./venv/bin/python -m worker.judge_calibrate report ../evaluation/judge/collect-2026-12-08-final.jsonl --out ../evaluation/judge/calibration-2026-12-08
```
Expected: recommended threshold 0.70 (or 0.65/0.75 — take what the curve says), doc-level
error inside 10%, backlog clearance >= 20%, stop rule PASS. If the error rate is above 10%,
stop and report the curve.

- [ ] **Step 3: Commit**

```bash
git add evaluation/judge search-service/app/config.py
```
```bash
git commit -m "eval(judge): calibrate the narrow judge on production; record the shipped numbers" -m "Pi-Session: 01a254b7-dc64-7531-b421-747e7482e9af"
```

---

### Task 12b: A CSV import clears the judge marker

A metadata import writes fields as `metadata_source='external'` (`importDocuments.ts:770-780`)
and never touches `verified_by`, so a person who corrects a judge-promoted document through
the catalogue import leaves it sitting in "Judge-promoted, not human-checked" forever. A
bulk import is a human edit: it clears the marker like any other.

**Files:**
- Modify: `src/db/queries/importDocuments.ts` (both update branches)
- Test: `src/__tests__/import-documents.db.test.ts`

- [ ] **Step 1: Failing test** — import an overwrite row (flat path) against a document with
`verified_by='judge'` and assert `verified_by` is `'human'` afterwards; and the same for the
fill-only-empty legacy path. Reuse the file's existing fixtures and helpers.

- [ ] **Step 2: Implement** — in both places an existing document's fields are written
(`docRepo.update({ id: existing.id }, updates)` at `importDocuments.ts:767` and `:849`), set
the marker when the update carries real changes:

```ts
        // A person editing a judge-promoted document has now checked it.
        if (existing.verifiedBy === 'judge') updates.verifiedBy = 'human'
```

Place it immediately before each `update` call, inside the same `if` that guarantees at
least one field changed (both branches already have that guard: `hasRealChanges` for the
flat path, `action === 'updated'` for the legacy path).

- [ ] **Step 3: Run**

```bash
npm run test:db -- import-documents
```
Expected: PASS, new and existing.

- [ ] **Step 4: Commit**

```bash
git add src/db/queries/importDocuments.ts src/__tests__/import-documents.db.test.ts
```
```bash
git commit -m "fix(judge): a catalogue CSV import clears the judge-promoted marker" -m "Pi-Session: 01a254b7-dc64-7531-b421-747e7482e9af"
```

---

### Task 10: `src/lib/judge.ts` — shared types and helpers

**Files:**
- Create: `src/lib/judge.ts`
- Test: `src/__tests__/judge-lib.test.ts`

- [ ] **Step 1: Write the failing test**

```ts
import { FIELD_LABEL, judgeReason, weakestField } from '@/lib/judge'

const fields = {
  title: { value: 'T', p: 0.97 },
  authors: { value: 'A', p: 0.41 },
  doi: { skipped: 'human' },
}

describe('weakestField', () => {
  it('returns the lowest-probability asked field', () => {
    expect(weakestField(fields)).toEqual({ field: 'authors', p: 0.41 })
  })
  it('ignores skipped fields and handles none', () => {
    expect(weakestField({ doi: { skipped: 'human' } })).toBeNull()
    expect(weakestField(null)).toBeNull()
  })
})

describe('judgeReason', () => {
  const base = { threshold: 0.72, promoted: false, error: null, fields }
  it('names the weakest field against the threshold', () => {
    expect(judgeReason({ ...base, score: 0.41 })).toBe(
      'Judge: Authors p=0.41 (threshold 0.72)',
    )
  })
  it('reports no verdict', () => {
    expect(
      judgeReason({ ...base, score: null, error: 'OpenRouter HTTP 403: budget' }),
    ).toBe('Judge: no verdict (OpenRouter HTTP 403: budget)')
  })
  it('reports a pass that was not promoted', () => {
    const passing = {
      title: { value: 'T', p: 0.97 },
      authors: { value: 'A', p: 0.9 },
    }
    expect(judgeReason({ ...base, fields: passing, score: 0.9 })).toBe(
      'Judge: passed (weakest Authors p=0.90) but was not auto-promoted',
    )
  })
  it('is null without a judgment', () => {
    expect(judgeReason(null)).toBeNull()
  })
  it('labels every extracted field', () => {
    expect(Object.keys(FIELD_LABEL)).toEqual([
      'title',
      'title_en',
      'authors',
      'doi',
      'year_published',
      'article_type',
      'wri_primary_office',
    ])
  })
})
```

- [ ] **Step 2: Run to confirm failure**

```bash
npx jest src/__tests__/judge-lib.test.ts
```
Expected: FAIL — cannot find module `@/lib/judge`.

- [ ] **Step 3: Implement** `src/lib/judge.ts`

```ts
/**
 * Metadata judge — shared shapes and display helpers for the admin UI.
 * Rows come from metadata_judgments (written by the Python worker,
 * search-service/worker/stages/judge.py).
 */

export interface JudgeFieldVerdict {
  value?: unknown
  p?: number
  skipped?: string
}
export type JudgeFields = Record<string, JudgeFieldVerdict>

export interface LatestJudgment {
  score: number | null
  threshold: number
  promoted: boolean
  error: string | null
  fields: JudgeFields
  model?: string
  createdAt?: string
}

/** Column name -> label, in extraction order. */
export const FIELD_LABEL: Record<string, string> = {
  title: 'Title',
  title_en: 'English title',
  authors: 'Authors',
  doi: 'DOI',
  year_published: 'Year',
  article_type: 'Type',
  wri_primary_office: 'Office',
}

export function weakestField(
  fields: JudgeFields | null | undefined,
): { field: string; p: number } | null {
  let weakest: { field: string; p: number } | null = null
  for (const [field, verdict] of Object.entries(fields ?? {})) {
    if (typeof verdict?.p !== 'number') continue
    if (!weakest || verdict.p < weakest.p) weakest = { field, p: verdict.p }
  }
  return weakest
}

/** One line for the review queue's "Why flagged" column; null = nothing to say. */
export function judgeReason(j: LatestJudgment | null | undefined): string | null {
  if (!j) return null
  if (j.error) return `Judge: no verdict (${j.error.slice(0, 80)})`
  const w = weakestField(j.fields)
  if (!w) return null
  const label = FIELD_LABEL[w.field] ?? w.field
  if (j.score != null && j.score >= j.threshold) {
    return `Judge: passed (weakest ${label} p=${w.p.toFixed(2)}) but was not auto-promoted`
  }
  return `Judge: ${label} p=${w.p.toFixed(2)} (threshold ${j.threshold.toFixed(2)})`
}
```

- [ ] **Step 4: Run test**

```bash
npx jest src/__tests__/judge-lib.test.ts
```
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/judge.ts src/__tests__/judge-lib.test.ts
```
```bash
git commit -m "feat(judge): shared judge types and display helpers" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 11: Review-queue queries and route

**Files:**
- Modify: `src/db/queries/reviewQueue.ts`
- Modify: `src/app/api/admin/review-queue/route.ts`
- Test: `src/__tests__/admin-review-queue.db.test.ts`

- [ ] **Step 1: Add failing DB tests** to `src/__tests__/admin-review-queue.db.test.ts`. Change the import to `import { getJudgePromoted, getReviewQueue } from '@/db/queries/reviewQueue'`, then add inside the `d(...)` block, after the existing `it`:

```ts
  it('carries the latest judgment on a queue row', async () => {
    await AppDataSource.query(
      `INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted, created_at)
       VALUES ($1, 'typesafe/jev-1.14', $2, 0.3, 0.72, false, now() - interval '1 hour'),
              ($1, 'typesafe/jev-1.14', $3, 0.41, 0.72, false, now())`,
      [
        docId,
        JSON.stringify({ title: { value: 'x', p: 0.3 } }),
        JSON.stringify({ authors: { value: 'A', p: 0.41 } }),
      ],
    )
    const items = await getReviewQueue()
    const item = items.find((i) => i.externalId === externalId)!
    expect(item.judge).toMatchObject({
      score: 0.41,
      threshold: 0.72,
      promoted: false,
      error: null,
      fields: { authors: { value: 'A', p: 0.41 } },
    })
  })

  it('lists judge-promoted searchable docs, weakest score first', async () => {
    const make = async (suffix: string, score: number) => {
      const [row] = await AppDataSource.query(
        `INSERT INTO documents (external_id, s3_key, title, status, verified_by)
         VALUES ($1, $2, 'Judge Doc', 'searchable', 'judge') RETURNING id`,
        [`${externalId}_${suffix}`, `documents/${externalId}_${suffix}.pdf`],
      )
      await AppDataSource.query(
        `INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted)
         VALUES ($1, 'typesafe/jev-1.14', '{}', $2, 0.72, true)`,
        [row.id, score],
      )
      return row.id as string
    }
    const high = await make('high', 0.97)
    const low = await make('low', 0.75)
    try {
      const items = await getJudgePromoted()
      const ids = items.map((i) => i.id)
      expect(ids.indexOf(low)).toBeLessThan(ids.indexOf(high))
      const lowItem = items.find((i) => i.id === low)!
      expect(lowItem.judge!.score).toBeCloseTo(0.75)
      expect(lowItem.promotedAt).toBeTruthy()
    } finally {
      await AppDataSource.query(`DELETE FROM documents WHERE id = ANY($1::uuid[])`, [
        [high, low],
      ])
    }
  })
```

- [ ] **Step 2: Run to confirm failure**

```bash
npm run test:db -- admin-review-queue
```
Expected: FAIL — `getJudgePromoted` is not exported / `item.judge` undefined. (Run `npm run migration:run` against the `qa` test database first if `metadata_judgments` is missing: `export DATABASE_URL=postgresql://askwri:password@localhost:5432/qa`, `export DATABASE_SSL=false`, `npm run migration:run`.)

- [ ] **Step 3: Implement** — replace `src/db/queries/reviewQueue.ts` with:

```ts
import { AppDataSource } from '../data-source'
import type { LatestJudgment } from '@/lib/judge'

export interface ReviewQueueItem {
  id: string
  externalId: string
  title: string | null
  language: string | null
  status: string
  extractionConfidence: number | null
  jobStatus: string | null
  jobError: string | null
  jobAttempts: number | null
  suggestedTagCount: number
  createdAt: string
  judge: LatestJudgment | null
}

export interface JudgePromotedItem {
  id: string
  externalId: string
  title: string | null
  language: string | null
  judge: LatestJudgment | null
  promotedAt: string | null
}

/** Latest metadata_judgments row per document, as `mj`. */
const LATEST_JUDGMENT = `
    LEFT JOIN LATERAL (
      SELECT score::float AS score, threshold::float AS threshold, promoted,
             error, fields, model, created_at
      FROM metadata_judgments
      WHERE document_id = d.id
      ORDER BY created_at DESC
      LIMIT 1
    ) mj ON true`

const JUDGE_OBJECT = `
    CASE WHEN mj.created_at IS NULL THEN NULL ELSE json_build_object(
      'score', mj.score, 'threshold', mj.threshold, 'promoted', mj.promoted,
      'error', mj.error, 'fields', mj.fields, 'model', mj.model,
      'createdAt', mj.created_at) END`

/**
 * Documents needing human attention: status needs_review/error, or whose
 * latest ingestion job errored out (job exhausted retries while the document
 * may still sit in draft/processing). Each row carries the latest judge
 * verdict, if any.
 */
export async function getReviewQueue(): Promise<ReviewQueueItem[]> {
  return AppDataSource.query(`
    SELECT d.id,
           d.external_id            AS "externalId",
           d.title,
           d.language,
           d.status,
           d.extraction_confidence::float AS "extractionConfidence",
           j.status                 AS "jobStatus",
           j.error                  AS "jobError",
           j.attempts               AS "jobAttempts",
           COALESCE(st.n, 0)        AS "suggestedTagCount",
           d.created_at             AS "createdAt",
           ${JUDGE_OBJECT}          AS judge
    FROM documents d
    LEFT JOIN LATERAL (
      SELECT status, error, attempts
      FROM ingestion_jobs
      WHERE document_id = d.id
      ORDER BY created_at DESC
      LIMIT 1
    ) j ON true
    LEFT JOIN LATERAL (
      SELECT count(*)::int AS n
      FROM document_tags dt
      WHERE dt.document_id = d.id AND dt.status = 'suggested'
    ) st ON true
    ${LATEST_JUDGMENT}
    WHERE d.status IN ('needs_review', 'error')
       OR j.status = 'error'
    ORDER BY d.created_at DESC
  `)
}

/**
 * Judge-promoted documents no person has checked yet (verified_by='judge'),
 * weakest score first: the narrowest passes are where a spot-check pays off.
 */
export async function getJudgePromoted(): Promise<JudgePromotedItem[]> {
  return AppDataSource.query(`
    SELECT d.id,
           d.external_id   AS "externalId",
           d.title,
           d.language,
           ${JUDGE_OBJECT} AS judge,
           p.created_at    AS "promotedAt"
    FROM documents d
    ${LATEST_JUDGMENT}
    LEFT JOIN LATERAL (
      SELECT created_at FROM metadata_judgments
      WHERE document_id = d.id AND promoted
      ORDER BY created_at DESC
      LIMIT 1
    ) p ON true
    WHERE d.status = 'searchable' AND d.verified_by = 'judge'
    ORDER BY mj.score ASC NULLS FIRST, d.created_at DESC
  `)
}
```

- [ ] **Step 4: Route** — in `src/app/api/admin/review-queue/route.ts`, import `getJudgePromoted` alongside `getReviewQueue` and replace the `items` line:

```ts
    const view = req.nextUrl.searchParams.get('view')
    const items =
      view === 'judge' ? await getJudgePromoted() : await getReviewQueue()
```

- [ ] **Step 5: Run tests**

```bash
npm run test:db -- admin-review-queue
```
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/db/queries/reviewQueue.ts src/app/api/admin/review-queue/route.ts src/__tests__/admin-review-queue.db.test.ts
```
```bash
git commit -m "feat(judge): judge verdicts on the review queue; judge-promoted list" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 12: `verified_by` transitions, Confirm, and the detail payload

**Files:**
- Modify: `src/db/queries/documentsAdmin.ts` (`AdminDocumentDetail`, `getAdminDocumentDetail`, `updateDocumentFields`, `setDocumentStatus`; new `verifyDocument`)
- Create: `src/app/api/admin/documents/[id]/verify/route.ts`
- Test: `src/__tests__/admin-documents.db.test.ts`

- [ ] **Step 1: Add failing DB tests** to `src/__tests__/admin-documents.db.test.ts`. Add `verifyDocument` and `getAdminDocumentDetail` to the import from `@/db/queries/documentsAdmin` (keep existing names), and append a new `describe` inside the file's top-level `d(...)` block, reusing its `identity` constant:

```ts
  describe('verified_by (metadata judge)', () => {
    let jid: string
    beforeEach(async () => {
      const [row] = await AppDataSource.query(
        `INSERT INTO documents (external_id, s3_key, title, status, verified_by, metadata_source)
         VALUES ($1, $2, 'Judged', 'searchable', 'judge', '{"authors":"llm"}') RETURNING id`,
        [`judge_vb_${Date.now()}`, `documents/judge_vb_${Date.now()}.pdf`],
      )
      jid = row.id
    })
    afterEach(async () => {
      await AppDataSource.query(`DELETE FROM audit_log WHERE entity_id = $1`, [jid])
      await AppDataSource.query(`DELETE FROM documents WHERE id = $1`, [jid])
    })
    const verifiedBy = async () =>
      (
        await AppDataSource.query(`SELECT verified_by FROM documents WHERE id = $1`, [jid])
      )[0].verified_by

    it('Confirm turns judge into human and audits it', async () => {
      expect(await verifyDocument(jid, identity)).toEqual({ ok: true })
      expect(await verifiedBy()).toBe('human')
      const [audit] = await AppDataSource.query(
        `SELECT action, before, after FROM audit_log WHERE entity_id = $1 AND action = 'verify'`,
        [jid],
      )
      expect(audit.before).toEqual({ verifiedBy: 'judge' })
      expect(audit.after).toEqual({ verifiedBy: 'human' })
    })

    it('Confirm refuses a document the judge did not promote', async () => {
      await AppDataSource.query(`UPDATE documents SET verified_by = NULL WHERE id = $1`, [jid])
      expect(await verifyDocument(jid, identity)).toEqual({
        error: 'only judge-promoted documents can be confirmed',
      })
    })

    it('a metadata edit marks a judge-promoted doc human-checked', async () => {
      await updateDocumentFields(jid, { authors: 'Lovelace, Ada' }, identity)
      expect(await verifiedBy()).toBe('human')
    })

    it('a human promote records human', async () => {
      await AppDataSource.query(
        `UPDATE documents SET status = 'needs_review', verified_by = NULL WHERE id = $1`,
        [jid],
      )
      await setDocumentStatus(jid, 'searchable', identity)
      expect(await verifiedBy()).toBe('human')
    })

    it('the detail payload carries the latest judgment', async () => {
      await AppDataSource.query(
        `INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted)
         VALUES ($1, 'typesafe/jev-1.14', '{"authors":{"value":"A","p":0.9}}', 0.9, 0.72, true)`,
        [jid],
      )
      const detail = await getAdminDocumentDetail(jid)
      expect(detail!.latestJudgment).toMatchObject({
        score: 0.9,
        threshold: 0.72,
        promoted: true,
        fields: { authors: { value: 'A', p: 0.9 } },
      })
      expect(detail!.document.verifiedBy).toBe('judge')
    })
  })
```

- [ ] **Step 2: Run to confirm failure**

```bash
npm run test:db -- admin-documents
```
Expected: FAIL — `verifyDocument` not exported.

- [ ] **Step 3: Implement in `src/db/queries/documentsAdmin.ts`**

(a) Import the type at the top: `import type { LatestJudgment } from '@/lib/judge'`.

(b) Add to `AdminDocumentDetail` after `latestJob`:
```ts
  latestJudgment: LatestJudgment | null
```

(c) In `getAdminDocumentDetail`, before the `return`:
```ts
  const judgments = await AppDataSource.query(
    `SELECT score::float AS score, threshold::float AS threshold, promoted, error,
            fields, model, created_at AS "createdAt"
     FROM metadata_judgments WHERE document_id = $1
     ORDER BY created_at DESC LIMIT 1`,
    [id],
  )
```
and change the return to:
```ts
  return {
    document,
    summaries,
    tags,
    collections,
    latestJob: jobs[0] ?? null,
    latestJudgment: judgments[0] ?? null,
  }
```

(d) In `updateDocumentFields`, directly after `if (updated.length === 0) return { updated }`:
```ts
  // A person editing a judge-promoted document has now checked it (judge spec §4.2).
  if (doc.verifiedBy === 'judge') doc.verifiedBy = 'human'
```

(e) In `setDocumentStatus`, replace `doc.status = toStatus` with:
```ts
  doc.status = toStatus
  // A person promoting (or restoring) a document vouches for its metadata.
  if (toStatus === 'searchable') doc.verifiedBy = 'human'
```

(f) Add after `setDocumentStatus`:
```ts
/**
 * Confirm a judge-promoted document's metadata: verified_by 'judge' -> 'human'.
 * This is the spot-check action on the review page's judge-promoted list.
 */
export async function verifyDocument(
  id: string,
  identity: AdminIdentity,
): Promise<{ ok: true } | { error: string } | null> {
  const doc = await AppDataSource.getRepository(Document).findOne({
    where: { id },
  })
  if (!doc) return null
  if (doc.verifiedBy !== 'judge') {
    return { error: 'only judge-promoted documents can be confirmed' }
  }
  await AppDataSource.transaction(async (em) => {
    await em.query(`UPDATE documents SET verified_by = 'human' WHERE id = $1`, [
      id,
    ])
    await em.query(
      `INSERT INTO audit_log (actor_user_id, source, action, entity_type, entity_id, before, after)
       VALUES ($1, $2, 'verify', 'document', $3, $4, $5)`,
      [
        auditActor(identity).actorUserId,
        auditActor(identity).source,
        id,
        { verifiedBy: 'judge' },
        { verifiedBy: 'human' },
      ],
    )
  })
  return { ok: true }
}
```

- [ ] **Step 4: Create the route** `src/app/api/admin/documents/[id]/verify/route.ts`

```ts
import { NextRequest, NextResponse } from 'next/server'
import { initializeDatabase } from '../../../../../../db/data-source'
import { verifyDocument } from '../../../../../../db/queries/documentsAdmin'
import { requireIdentity } from '../../../../../../lib/auth/identity'
import { internalError, isUuid } from '../../../../../../lib/api-error'
export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'

/** Confirm a judge-promoted document's metadata (editor role, like promote). */
export async function POST(
  req: NextRequest,
  { params }: { params: Promise<{ id: string }> },
) {
  const { identity, response } = await requireIdentity(req)
  if (response) return response
  try {
    const { id } = await params
    if (!isUuid(id))
      return NextResponse.json({ ok: false, error: 'not found' }, { status: 404 })
    await initializeDatabase()
    const result = await verifyDocument(id, identity!)
    if (!result)
      return NextResponse.json({ ok: false, error: 'not found' }, { status: 404 })
    if ('error' in result)
      return NextResponse.json(
        { ok: false, error: result.error },
        { status: 400 },
      )
    return NextResponse.json({ ok: true, verifiedBy: 'human' })
  } catch (err) {
    return internalError(err)
  }
}
```

- [ ] **Step 5: Run tests**

```bash
npm run test:db -- admin-documents
```
Expected: PASS (new and existing).

- [ ] **Step 6: Commit**

```bash
git add src/db/queries/documentsAdmin.ts "src/app/api/admin/documents/[id]/verify/route.ts" src/__tests__/admin-documents.db.test.ts
```
```bash
git commit -m "feat(judge): verified_by transitions, Confirm route, latest judgment in detail" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 13: Review page — judge reasons and the judge-promoted list

**Files:**
- Modify: `src/app/admin/review/page.tsx`

- [ ] **Step 1: Types and data** — import `import { judgeReason, weakestField, FIELD_LABEL, type LatestJudgment } from '@/lib/judge'`. Add `judge: LatestJudgment | null` to `QueueItem`. Add:

```tsx
interface JudgePromotedItem {
  id: string
  externalId: string
  title: string | null
  language: string | null
  judge: LatestJudgment | null
  promotedAt: string | null
}
```
State: `const [judged, setJudged] = useState<JudgePromotedItem[]>([])`. In `load`, fetch it alongside the others:

```tsx
      const [queueBody, healthBody, judgedBody] = await Promise.all([
        adminFetch<{ items: QueueItem[] }>('/api/admin/review-queue'),
        adminFetch<{ health: CorpusHealth }>('/api/admin/corpus-health'),
        adminFetch<{ items: JudgePromotedItem[] }>(
          '/api/admin/review-queue?view=judge',
        ),
      ])
      setItems(queueBody.items)
      setHealth(healthBody.health)
      setJudged(judgedBody.items)
```

- [ ] **Step 2: "Why flagged"** — replace the cell's expression (the `item.jobError ? … : '—'` chain) with:

```tsx
                  {item.jobError
                    ? `Job error: ${item.jobError.slice(0, 80)}${item.jobError.length > 80 ? '…' : ''} (${item.jobAttempts} attempt(s))`
                    : item.extractionConfidence != null &&
                        item.extractionConfidence < 0.7
                      ? `Low confidence (${item.extractionConfidence.toFixed(2)} < 0.7): the PDF may not have parsed cleanly`
                      : (judgeReason(item.judge) ??
                        (item.status === 'needs_review'
                          ? 'Not yet checked by the metadata judge'
                          : '—'))}
```

- [ ] **Step 3: Confidence tooltip** — change its `help` to:
`'How cleanly the PDF text was extracted, from 0 to 1. Below 0.7 the document always waits here for a person; at 0.7 or above the metadata judge checks it.'`

- [ ] **Step 4: Judge-promoted section** — insert directly before the existing footer `<Text style={{ fontSize: 13, color: '#595959' }}>` that explains Promote/Re-ingest:

```tsx
      <Heading as='h2' size='md' mt={8} mb={2}>
        Judge-promoted, not human-checked ({judged.length})
      </Heading>
      <Text style={{ fontSize: 13, color: '#595959', marginBottom: 8 }}>
        These went live automatically because the metadata judge was confident
        about the four fields it checks (title, English title, authors, DOI).
        Lowest scores first: open one, check its fields, and press Confirm (or
        correct a field) to mark it human-checked.
      </Text>
      {judged.length === 0 ? (
        <Text style={{ color: '#555', marginBottom: 24 }}>
          Nothing waiting for a spot-check.
        </Text>
      ) : (
        <table
          style={{ borderCollapse: 'collapse', width: '100%', marginBottom: 24 }}
        >
          <thead>
            <tr>
              {['Document', 'Lang', 'Judge score', 'Weakest field', 'Promoted'].map(
                (h) => (
                  <th
                    key={h}
                    scope='col'
                    style={{ ...cell, textAlign: 'left', background: '#f7f7f7' }}
                  >
                    {h}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {judged.map((item) => {
              const w = weakestField(item.judge?.fields)
              return (
                <tr key={item.id}>
                  <td style={cell}>
                    <Link
                      href={`/admin/documents/${item.id}`}
                      style={{ textDecoration: 'underline' }}
                    >
                      {item.title || item.externalId}
                    </Link>
                  </td>
                  <td style={cell}>{item.language ?? '—'}</td>
                  <td style={cell}>
                    {item.judge?.score != null ? item.judge.score.toFixed(2) : '—'}
                  </td>
                  <td style={cell}>
                    {w ? `${FIELD_LABEL[w.field] ?? w.field} (${w.p.toFixed(2)})` : '—'}
                  </td>
                  <td style={cell}>
                    {item.promotedAt
                      ? new Date(item.promotedAt).toLocaleDateString()
                      : '—'}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
```

- [ ] **Step 5: Footer copy** — append to the existing footer `<Text>` after the Re-ingest sentence:

```tsx
        {' '}
        <strong>Confirm</strong> (on a judge-promoted document&apos;s page) =
        mark its metadata as checked by a person.
```

- [ ] **Step 6: Typecheck, lint, test**

```bash
npx tsc --noEmit
```
```bash
npm run lint
```
```bash
npm test
```
Expected: no errors; all pass.

- [ ] **Step 7: Commit**

```bash
git add src/app/admin/review/page.tsx
```
```bash
git commit -m "feat(judge): review page shows judge verdicts and the judge-promoted list" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 14: Document editor — JudgePanel and Confirm

**Files:**
- Create: `src/app/admin/components/JudgePanel.tsx`
- Modify: `src/app/admin/documents/[id]/page.tsx`

- [ ] **Step 1: Create** `src/app/admin/components/JudgePanel.tsx`

```tsx
'use client'

import { Box, Heading, Text } from '@chakra-ui/react'
import { actionButton } from '../lib/buttonStyles'
import { FIELD_LABEL, type LatestJudgment } from '@/lib/judge'

const cell: React.CSSProperties = {
  padding: '4px 10px',
  borderBottom: '1px solid #eee',
  fontSize: 13,
}

/**
 * The metadata judge's latest verdict for one document: each extracted field's
 * probability of being right, the weakest highlighted against the threshold,
 * and Confirm when the judge promoted the document and no person has checked it.
 */
export const JudgePanel = ({
  judgment,
  verifiedBy,
  busy,
  onConfirm,
}: {
  judgment: LatestJudgment | null
  verifiedBy: string | null
  busy: boolean
  onConfirm: () => void
}) => {
  if (!judgment) return null
  return (
    <Box mb={6}>
      <Heading as='h3' size='sm' mb={2}>
        Metadata judge
      </Heading>
      {verifiedBy === 'judge' && (
        <Text style={{ fontSize: 13, color: '#8a5a15', marginBottom: 8 }}>
          Promoted automatically by the metadata judge; no person has checked
          it yet.
        </Text>
      )}
      {judgment.error ? (
        <Text style={{ fontSize: 13, color: '#C11101' }}>
          No verdict: {judgment.error}
        </Text>
      ) : (
        <table style={{ borderCollapse: 'collapse', marginBottom: 8 }}>
          <tbody>
            {Object.keys(FIELD_LABEL).map((f) => {
              const v = judgment.fields[f]
              if (!v) return null
              const low = typeof v.p === 'number' && v.p < judgment.threshold
              return (
                <tr key={f}>
                  <td style={cell}>{FIELD_LABEL[f]}</td>
                  <td
                    style={{
                      ...cell,
                      color: low ? '#C11101' : undefined,
                      fontWeight: low ? 600 : undefined,
                    }}
                  >
                    {v.skipped
                      ? `not checked (set by ${v.skipped})`
                      : `${(v.p ?? 0).toFixed(2)} likely correct`}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
      <Text style={{ fontSize: 12, color: '#595959', marginBottom: 8 }}>
        Score {judgment.score != null ? judgment.score.toFixed(2) : '—'} (the
        weakest field); threshold {judgment.threshold.toFixed(2)}
        {judgment.model ? ` · ${judgment.model}` : ''}
      </Text>
      {verifiedBy === 'judge' && (
        <button
          onClick={onConfirm}
          disabled={busy}
          className='admin-btn'
          style={actionButton}
          title='Mark this document’s metadata as checked by a person.'
        >
          Confirm
        </button>
      )}
    </Box>
  )
}
```

- [ ] **Step 2: Wire it into the editor** (`src/app/admin/documents/[id]/page.tsx`)

(a) Imports: `import { JudgePanel } from '../../components/JudgePanel'` and `import type { LatestJudgment } from '@/lib/judge'`.

(b) `Detail` interface: add `latestJudgment: LatestJudgment | null`.

(c) After the `setStatus` function, add:

```tsx
  const confirmMetadata = async () => {
    setBusy(true)
    try {
      setError(null)
      setNotice(null)
      await adminFetch(`/api/admin/documents/${id}/verify`, { method: 'POST' })
      setNotice('Confirmed: metadata marked as checked by a person.')
      await load()
    } catch (err: any) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }
```

(d) Directly above the `<div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>` that holds the Promote / Restore / Withdraw buttons, render:

```tsx
            <JudgePanel
              judgment={detail.latestJudgment}
              verifiedBy={doc?.verifiedBy ?? null}
              busy={busy}
              onConfirm={confirmMetadata}
            />
```

- [ ] **Step 3: Typecheck, lint, test**

```bash
npx tsc --noEmit
```
```bash
npm run lint
```
```bash
npm test
```

- [ ] **Step 4: Look at it** — `npm run dev`, sign in as `admin`/`admin-local-password`, insert a judged document locally:

```bash
/opt/homebrew/opt/libpq/bin/psql postgresql://askwri:password@localhost:5432/askwri -c "UPDATE documents SET verified_by='judge' WHERE id=(SELECT id FROM documents WHERE status='searchable' LIMIT 1) RETURNING id"
```
```bash
/opt/homebrew/opt/libpq/bin/psql postgresql://askwri:password@localhost:5432/askwri -c "INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted) SELECT id, 'typesafe/jev-1.14', '{\"title\":{\"value\":\"x\",\"p\":0.97},\"authors\":{\"value\":\"y\",\"p\":0.74}}', 0.74, 0.72, true FROM documents WHERE verified_by='judge'"
```
Check `/admin/review` lists it under "Judge-promoted, not human-checked", the editor shows the panel, and Confirm removes it from the list. Use `/browse` for screenshots if the user wants to see it.

- [ ] **Step 5: Commit**

```bash
git add src/app/admin/components/JudgePanel.tsx "src/app/admin/documents/[id]/page.tsx"
```
```bash
git commit -m "feat(judge): editor shows per-field judge probabilities and Confirm" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 15: User-facing docs

**Files:**
- Modify: `src/app/admin/guide/page.tsx` (pipeline paragraph ~269-276; FAQ "What does confidence mean?" ~334-340)
- Modify: `src/app/admin/components/StatusChip.tsx` (`needs_review`, `searchable` help)
- Modify: `src/app/admin/layout.tsx:12` (Review nav help)

- [ ] **Step 1: Guide — pipeline paragraph.** Replace the paragraph beginning "Once a PDF is uploaded, the worker moves it through six stages" with:

```tsx
    <p style={{ marginBottom: 8 }}>
      Once a PDF is uploaded, the worker moves it through seven stages: read the
      PDF text (parse), detect the language, write summaries, suggest tags
      (classify), index the document for search (embed), a quality gate
      (publish) that records an extraction-confidence score, and a metadata
      check (judge). The judge is a decision model that checks four extracted
      fields against the document&apos;s own text: title, English title, authors
      and DOI. When it is confident all four are right, the document goes live
      automatically and is listed on the Review page under
      &quot;Judge-promoted, not human-checked&quot; for a spot-check. Otherwise it
      waits in needs_review for a person, and so does any document whose text
      extracted poorly. The judge does not check publication year, document type
      or office — those are classifications, left to a person — and it never
      second-guesses a field a person has set by hand. If a stage fails it
      retries automatically before the document is marked error.
    </p>
```

- [ ] **Step 2: Guide — FAQ.** Replace the "What does confidence mean?" answer paragraph with:

```tsx
    <p style={{ marginBottom: 12 }}>
      There are two scores. Extraction confidence (0 to 1) is how cleanly the
      PDF text was extracted; below 0.7 the document always waits in
      needs_review for a person. The judge score (0 to 1) is the metadata
      judge&apos;s probability that the weakest extracted field is correct; at
      or above its threshold the document is promoted automatically. A
      document&apos;s page shows the judge&apos;s probability for every field.
    </p>
    <p style={{ marginBottom: 4 }}>
      <strong>A document went live without anyone promoting it.</strong>
    </p>
    <p style={{ marginBottom: 12 }}>
      The metadata judge promoted it. It is listed on the Review page under
      &quot;Judge-promoted, not human-checked&quot;, weakest scores first. Open
      it, check the fields, and press Confirm, or correct a field (saving an
      edit also marks it checked). The judge checked the title, English title,
      authors and DOI only — publication year, document type and office are
      worth a look while you are there. To take it out of search, Withdraw it
      as usual. URL and publication date are not extracted from the PDF, so a
      judge-promoted document may still need them filled in.
    </p>
```

- [ ] **Step 3: StatusChip help text**

```ts
  needs_review: {
    color: '#8a5a15',
    bg: '#fdf3e0',
    help: 'Waiting for a person: the metadata judge was not confident the title, English title, authors and DOI are right, or the PDF text extracted poorly. Not publicly searchable until someone promotes it.',
  },
  searchable: {
    color: '#0A6640',
    bg: '#e4f2ea',
    help: 'Live in the public search corpus — users can find and read it. Promoted by a person, or automatically by the metadata judge (see the Review page).',
  },
```

- [ ] **Step 4: Admin nav help** (`src/app/admin/layout.tsx:12`)

```ts
    help: 'Documents waiting for a person (the metadata judge was not confident, the PDF parsed poorly, or the worker failed), plus judge-promoted documents to spot-check. Promote to make them searchable, or re-ingest to retry.',
```

- [ ] **Step 5: Format, lint, test**

```bash
npm run format:check
```
If it reports these files, run `npx prettier --write src/app/admin/guide/page.tsx src/app/admin/components/StatusChip.tsx src/app/admin/layout.tsx src/app/admin/review/page.tsx src/app/admin/components/JudgePanel.tsx "src/app/admin/documents/[id]/page.tsx" src/lib/judge.ts src/db/queries/reviewQueue.ts src/db/queries/documentsAdmin.ts`.
```bash
npm run lint
```
```bash
npm test
```

- [ ] **Step 6: Commit**

```bash
git add src/app/admin/guide/page.tsx src/app/admin/components/StatusChip.tsx src/app/admin/layout.tsx
```
```bash
git commit -m "docs(admin): guide, status glossary and nav help describe the metadata judge" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 16: Engineering docs

**Files:**
- Modify: `CLAUDE.md` (Conventions → write ownership)
- Modify: `docs/document-management.md` (§ around lines 130, 255, 266 that say the worker never auto-publishes)
- Modify: `docs/runbooks/local-testing.md` (~243-244, "All documents wait in needs_review")
- Modify: `search-service/worker/stages/publish.py` (module docstring, first paragraph)

- [ ] **Step 1: CLAUDE.md ownership.** In the write-ownership bullet, change the Python list to include the judge:
  - after "`keyword_vocab` (raw SQL)," add "`metadata_judgments` (judge stage, append-only),"
  - change "may also write `documents` (draft rows + status/language/title_en/extraction_confidence updates)" to "may also write `documents` (draft rows + status/language/title_en/extraction_confidence updates, and `verified_by='judge'` on a judge promotion)".

- [ ] **Step 2: `docs/document-management.md`.** Read lines 120-140 and 245-275. Replace each "Since issue #310 the worker never auto-publishes" statement with the current behaviour, and add a subsection:

```markdown
### Metadata judge (2026-12)

After `publish`, the `judge` stage asks a System One decision model
(`judge_model`, via OpenRouter's Decisions API on the WRI key) one yes/no
question per LLM-extracted field. `score` = the weakest field's probability. A
`needs_review` document with a clean parse (extraction_confidence >= 0.7) and
`score >= judge_threshold` becomes `searchable` with `verified_by='judge'`,
audited `source='judge'`. Fields with `human`/`external` provenance are not
asked. Every run appends to `metadata_judgments`. Judge-promoted documents are
listed on the review page until a person confirms or edits them
(`verified_by='human'`). Threshold calibration: `worker/judge_calibrate.py`,
results in `evaluation/judge/`. Backfill: `python -m worker.judge_backlog
[--apply]` in the worker container. Spec:
`docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md`.
```

- [ ] **Step 3: `docs/runbooks/local-testing.md`.** Replace "All documents wait in needs_review" wording at ~243-244 with: "Documents wait in needs_review unless the judge stage promotes them. Locally the judge only runs with `OPENROUTER_API_KEY` set; without it the stage records nothing and every document waits in needs_review as before."

- [ ] **Step 4: `publish.py` docstring.** Replace its first paragraph with:

```python
"""Stage: quality gate — record extraction_confidence, then park or restore.

publish never promotes a NEW document (issue #310): it lands at needs_review.
The next stage, judge (worker/stages/judge.py), may promote it when the
metadata judge is confident about the four fields it checks (title, English
title, authors, DOI); otherwise only a
human promote (admin UI → /api/admin/documents/[id]/status, which also
triggers /reindex) makes it searchable.
```
(keep the rest of the docstring unchanged).

- [ ] **Step 5: Commit**

```bash
git add CLAUDE.md docs/document-management.md docs/runbooks/local-testing.md search-service/worker/stages/publish.py
```
```bash
git commit -m "docs: metadata judge in ownership, as-built reference and local testing" -m "Claude-Session: https://claude.ai/code/session_01H8Fiuu6oMdiaYg9cUkEekF"
```

---

### Task 17: Full verification

- [ ] **Step 1: Everything green**

```bash
npm run lint
```
```bash
npm run format:check
```
```bash
npm test
```
```bash
npm run test:db
```
```bash
npm run test:python
```
```bash
npx next build --webpack
```
Expected: all pass. Report any failure with its output; do not proceed on red.

- [ ] **Step 2: Local end-to-end with a real judge call** (uses WRI's key; one call)

```bash
./scripts/with-worker-key.sh production bash -c 'cd search-service && ./venv/bin/python -m worker.judge_backlog'
```
Expected: one `DRY …` line per local `needs_review` document and a `DRY RUN:` summary, nothing written. Any `error` mentioning 402/403 = budget: stop and tell the user.

---

### Task 18: PR, QA, production release, backfill

These steps are outward-facing. Confirm with the user before each of: opening the PR, merging, the production release, and `--apply`.

- [ ] **Step 1: Push and open the PR against `qa`**

```bash
git push -u origin feature/judge-autopromote
```
```bash
gh pr create --base qa --title "feat: metadata judge and auto-promote" --body-file /private/tmp/claude-501/s/000384246945/scratchpad/pr-body.md
```
PR body: spec link, calibration headline (model, threshold, clearance, error rate, backlog forecast), the migration, the new stage, UI, docs; ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

- [ ] **Step 2: QA after merge.** The push to `qa` deploys QA (migrations run with the app). QA's worker is scaled to 0 (QA is a mirror), so verify with a dry run against QA's database:

```bash
./scripts/with-remote-env.sh qa ./scripts/with-worker-key.sh qa bash -c 'cd search-service && ./venv/bin/python -m worker.judge_backlog'
```
Expected: verdict lines and a summary; QA's `metadata_judgments` stays empty (dry run). Check `/admin/review` on QA renders the new section (empty).

- [ ] **Step 3: Production release.** Follow `docs/runbooks/production-release.md` start to finish (branch reconciliation, assert the live image SHA, **force a new deployment of the ingestion worker** so it runs the new image, §0). Then confirm the migration ran:

```bash
./scripts/with-remote-env.sh production /opt/homebrew/opt/libpq/bin/psql -c "\d metadata_judgments"
```

- [ ] **Step 4: Backfill dry run in the production worker container**

```bash
aws ecs list-tasks --cluster askwri-app-production-cluster --service-name askwri-app-production-ingestion-worker --region us-east-2
```
```bash
aws ecs execute-command --cluster askwri-app-production-cluster --task <task-id> --container askwri-app-production-ingestion-worker --interactive --command "python -m worker.judge_backlog"
```
Compare the `DRY RUN` promoted count with the calibration forecast (Task 9). A large gap means the backlog differs from the calibration set: stop and tell the user.

- [ ] **Step 5: Apply** (after the user's go-ahead)

```bash
aws ecs execute-command --cluster askwri-app-production-cluster --task <task-id> --container askwri-app-production-ingestion-worker --interactive --command "python -m worker.judge_backlog --apply"
```

- [ ] **Step 6: Verify the result**

```bash
./scripts/with-remote-env.sh production /opt/homebrew/opt/libpq/bin/psql -c "select status, verified_by, count(*) from documents group by 1,2 order by 1,2"
```
Expected: `searchable/judge` ≈ the dry-run promoted count; `needs_review` reduced by the same amount. Spot-check three judge-promoted documents in the admin UI with the user.
