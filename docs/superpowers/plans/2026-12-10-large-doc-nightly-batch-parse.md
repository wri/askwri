# Large-document parsing and nightly batch parse — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every PDF the intake accepts parses page by page under Sonnet without one page failing the document. Parsing defaults to a nightly OpenRouter batch at midnight US Eastern, with a per-document "parse now" option.

**Architecture:** A per-page results table (`parse_pages`), filled by two paths: real time (the worker, page-parallel) and a nightly OpenRouter batch (submitted and collected inside the worker loop). A recovery ladder finishes every page the same way whichever path produced it. The parse stage becomes "make sure every non-blank page has a result, then stitch". It can now *defer* (`'deferred'` outcome → `queue.defer`), so a nightly job waits in `queued` with `awaiting_batch=true` until the collector clears it.

**Tech Stack:** Python 3.12, psycopg 3, `requests` (OpenRouter chat and batches), pypdf, **pypdfium2 + Pillow (new)**, boto3; Next.js 16 / TypeORM 0.3 / Jest on the app tier.

**Spec:** `docs/superpowers/specs/2026-12-10-large-doc-nightly-batch-parse-design.md` (read it first; section numbers below refer to it).

---

## Ground rules for this plan

- Work in the worktree `/Users/davidgutelius/dev/askwrimvp/.claude/worktrees/large-doc-ingestion`, branch `worktree-large-doc-ingestion`. Never push to `main` or `production`. Pushing to `qa` deploys QA; nothing in this plan pushes. The final PR targets `qa`.
- **Python tests:** `cd search-service && ./venv/bin/python -m pytest tests/<file>.py -v`. DB-backed tests (`test_worker_queue.py`, `test_worker_stages.py`, and the new `*_db` tests) need the local Postgres from `./scripts/local-bootstrap.sh` and `DATABASE_URL` set. They create their own scratch databases and apply the TypeORM migrations themselves. A skip is **not** a pass. Run DB tests with `REQUIRE_DB_TESTS=1`.
- **App tests:** `npx jest <path>`; `npm run lint`; `npm run format:check`.
- One command per Bash call (no `&&`, `;`, pipes or `VAR=x cmd` prefixes). Export environment variables in a separate call.
- Commit after every task. Messages: `feat(parse): …`, `fix(…)`, `test(…)`, `docs(…)`. No `Co-Authored-By` trailer.
- Spec deviations this plan makes deliberately, each for a reason given in place:
  1. Single-page files are deleted after the document is stitched, instead of a 14-day bucket lifecycle rule. `askwri-data` is shared, and a Terraform lifecycle resource would replace any existing rules.
  2. Oversized (> 22MB) pages are never put in a batch. They go through the image path in real time when the job is next claimed. Batch items are PDF pages only.
  3. The quality check reads the reference text with pdfium, as the evaluation does (`score_text_layer.py`), not pypdf.
  4. A batch item whose request errored goes back to `pending` once. After a second error it is handed to real time (status `returned` with no text), so a page that always errors cannot wait night after night.
  5. The collector only stores batch replies (status `returned`). The ladder finalizes them on the next claim, including the quality record and the page-problem checks. One code path finishes every page, whichever path produced it.
  6. A submit that OpenRouter rejects, a batch that is orphaned, and a batch past 30 hours all send their documents to real time (`parse_mode='immediate'`). Without that, they would park again for another night.

## File map

| File | Responsibility |
|---|---|
| `search-service/requirements.in` / `.txt` / `requirements-dev.txt` | + `pypdfium2`, `Pillow` |
| `search-service/app/config.py` | batch, page-file and ladder settings |
| `src/db/migrations/1797000000000-ParsePages.ts` | `parse_pages`, `parse_batches`, two `ingestion_jobs` columns, `document_texts.parse_notes` |
| `src/db/entities/IngestionJob.entity.ts` | map `parse_mode`, `awaiting_batch` |
| `search-service/worker/parsing/render.py` (new) | page → JPEG (whole or top/bottom half); page text layer via pdfium |
| `search-service/scripts/probe_parse_batch.py` (new) | probe 5.4 and parity gate |
| `search-service/worker/parsing/policy.py` | p4: ladder constants, image and batch builders, fingerprint |
| `search-service/worker/parsing/openrouter.py` | transport only: `request()` → `Attempt`; fatal vs transient |
| `search-service/worker/parsing/quality.py` (new) | numbers-kept score (flag-only) |
| `search-service/worker/parsing/ladder.py` (new) | one page → `PageOutcome` (spec 4.2) |
| `search-service/worker/parsing/pages.py` | `iter_pages()` streaming split |
| `search-service/worker/parsing/pagefiles.py` (new) | single-page files in S3 or a local dir |
| `search-service/worker/parsing/store.py` (new) | `parse_pages` reads and writes |
| `search-service/worker/parsing/document.py` | orchestrator: split → run → assemble, or `DEFERRED` |
| `search-service/worker/stages/parse.py` | sonnet path through `document.parse_with_pages`; `parse_notes`; no connection held across model calls |
| `search-service/worker/queue.py` | `enqueue(parse_mode)`, `defer`, `parse_mode_for`, claim skips awaiting |
| `search-service/worker/main.py` | `'deferred'` outcome; `batch.tick()` in the loop |
| `search-service/worker/parsing/batch_client.py` (new) | OpenRouter `/api/v1/batches` calls |
| `search-service/worker/parsing/batch.py` (new) | schedule, submit, collect, reconcile, 30h rule, kill-switch release |
| `search-service/worker/intake_s3.py` | read `parse-mode` object metadata |
| `search-service/scripts/reingest_all.py` | `--immediate`; `--reparse` also clears `parse_pages` |
| `search-service/scripts/batch_parse.py` | `_wait_for_open_jobs` ignores awaiting jobs |
| `src/app/api/admin/intake/route.ts` | `immediate` form field → S3 metadata |
| `src/db/queries/documentsAdmin.ts`, `src/app/api/admin/documents/[id]/reingest/route.ts` | "Re-ingest now"; detail exposes parse state |
| `src/db/queries/workerHealth.ts` | waiting jobs counted apart; new `waiting` status |
| `src/app/admin/upload/page.tsx`, `src/app/admin/documents/[id]/page.tsx` | checkbox, buttons, nightly note, status line |
| `CLAUDE.md`, `docs/document-management.md`, `.env.example`, `docs/runbooks/pdf-parser-migration.md` | ownership, settings, operations |

---

# Part A — Foundations

### Task A1: Add pypdfium2 and Pillow to the worker image

**Files:**
- Modify: `search-service/requirements.in`
- Regenerate: `search-service/requirements.txt`, `search-service/requirements-dev.txt` (never by hand)

- [ ] **Step 1: Add the two lines** to `search-service/requirements.in`, directly under the `pypdf>=6.21.4` line:

```text
pypdfium2>=4.30.0    # parse ladder: render oversized/overflowing pages; page text layer
Pillow>=11.0.0       # parse ladder: encode rendered pages as JPEG
```

- [ ] **Step 2: Regenerate the pins**

Run: `search-service/scripts/compile-requirements.sh`
Expected: exits 0. `requirements.txt` gains `pypdfium2==…` and `pillow==…`. Read the script first if `requirements-dev.txt` is not regenerated too. Pass the dev flag it documents.

- [ ] **Step 3: Install into the local venv**

Run: `search-service/venv/bin/python -m pip install -r search-service/requirements-dev.txt`
If the venv has no pip shim (CLAUDE.md), run `search-service/venv/bin/python -m ensurepip` first.

- [ ] **Step 4: Smoke-test the import**

Run: `search-service/venv/bin/python -c "import pypdfium2, PIL; print(pypdfium2.V_PYPDFIUM2, PIL.__version__)"`
Expected: two version strings.

- [ ] **Step 5: Commit**

```bash
git add search-service/requirements.in search-service/requirements.txt search-service/requirements-dev.txt
git commit -m "build(parse): add pypdfium2 and Pillow for the page image path"
```

### Task A2: Settings

**Files:**
- Modify: `search-service/app/config.py` (after `force_reparse: bool = False`, around line 255)
- Modify: `search-service/tests/test_model_pins.py`
- Test: `search-service/tests/test_config.py`

- [ ] **Step 1: Write the failing tests.** Append to `search-service/tests/test_config.py`:

```python
def test_batch_parse_settings_default_off_and_eastern_midnight():
    from app.config import Settings
    s = Settings()
    assert s.parse_batch_enabled is False
    assert s.parse_batch_timezone == "America/New_York"
    assert s.parse_batch_submit_local == "00:00"
    assert s.parse_batch_max_pages == 5000
    assert s.parse_batch_stale_hours == 30
    assert s.parse_batch_file_transport == "url"
    assert s.parse_pages_s3_prefix == "derived/parse-pages/"
    assert s.parse_length_retry is True
    assert s.parse_quality_flag_below == 0.85


def test_batch_file_transport_is_validated():
    import pytest
    from pydantic import ValidationError
    from app.config import Settings
    with pytest.raises(ValidationError):
        Settings(parse_batch_file_transport="ftp")
```

Append to `search-service/tests/test_model_pins.py`:

```python
def test_batch_route_names_the_parser_model():
    """The batch route is the same model as the real-time route; a ':batch'
    suffix (if OpenRouter needs one, probe 5.4) is the only allowed difference."""
    from app.config import Settings
    s = Settings()
    assert s.parse_batch_route.split(":")[0] == s.parse_openrouter_model
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_config.py tests/test_model_pins.py -v`
Expected: FAIL with `AttributeError: 'Settings' object has no attribute 'parse_batch_enabled'`.

- [ ] **Step 3: Add the settings** in `app/config.py` directly after `force_reparse: bool = False`:

```python
    # Nightly batch parse (docs/superpowers/specs/2026-12-10-large-doc-nightly-batch-parse-design.md).
    # Off: every job parses in real time whatever its parse_mode (the kill
    # switch, and the default until rollout). Results of batches already
    # submitted are still collected while off.
    parse_batch_enabled: bool = False
    parse_batch_timezone: str = "America/New_York"
    parse_batch_submit_local: str = "00:00"   # HH:MM in parse_batch_timezone
    parse_batch_max_pages: int = 5000         # per night; the rest goes first the next night
    parse_batch_poll_minutes: int = 10        # how often submitted batches are checked
    parse_batch_stale_hours: int = 30         # submitted longer ago than this -> real time
    # Same model as parse_openrouter_model (tests/test_model_pins.py).
    parse_batch_route: str = "anthropic/claude-sonnet-5.5"
    # How a batch item reaches its page: "url" (presigned S3 link, fetched when
    # the batch runs) or "inline" (base64; needs OpenRouter to enable inline
    # files on the account). Decided by probe 5.4.1.
    parse_batch_file_transport: Literal["url", "inline"] = "url"
    parse_page_url_ttl_s: int = 172800        # presigned link lifetime (48h)
    # Single-page files (split once, reused by batch, recovery and resume).
    # Deleted once the document's text is stitched.
    parse_pages_s3_prefix: str = "derived/parse-pages/"
    # finish=length: one retry at policy.LENGTH_RETRY_MAX_TOKENS before the
    # split. Probe 5.4.3: false when the overflow is repetition, not reasoning.
    parse_length_retry: bool = True
    # Flag-only quality check (spec 4.3): pages under this numbers-kept ratio
    # are flagged low_quality. Never retries or fails anything.
    parse_quality_flag_below: float = 0.85
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_config.py tests/test_model_pins.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/app/config.py search-service/tests/test_config.py search-service/tests/test_model_pins.py
git commit -m "feat(parse): nightly batch and page-ladder settings (off by default)"
```

### Task A3: Migration and entity

**Files:**
- Create: `src/db/migrations/1797000000000-ParsePages.ts`
- Modify: `src/db/entities/IngestionJob.entity.ts`
- Test: `search-service/tests/test_parse_pages_schema_db.py` (new)

- [ ] **Step 1: Write the failing test** `search-service/tests/test_parse_pages_schema_db.py`. It reuses the scratch-DB pattern from `test_worker_queue.py`; copy that file's `_SUPERDB_URL`, `_REPO_ROOT` and session fixture shape, under a distinct DB name:

```python
"""Schema for the page store and nightly batch (migration 1797000000000)."""
import os
import subprocess
import uuid

import psycopg
import pytest

from tests.conftest import _check_db_required

_check_db_required()
pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set")

_SUPERDB_URL = "postgresql://askwri:password@localhost:5432/postgres"
_TEST_DB = "askwri_parse_pages_schema_test"
_TEST_DB_URL = f"postgresql://askwri:password@localhost:5432/{_TEST_DB}"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(scope="module")
def db():
    with psycopg.connect(_SUPERDB_URL, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
        c.execute(f"CREATE DATABASE {_TEST_DB}")
    # Same command and env as test_worker_queue.py's session fixture.
    env = {**os.environ, "DATABASE_URL": _TEST_DB_URL, "DATABASE_SSL": "false", "DOTENV_CONFIG_PATH": ""}
    result = subprocess.run(["npm", "run", "migration:run"], cwd=_REPO_ROOT, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, f"migration:run failed:\n{result.stdout}\n{result.stderr}"
    yield _TEST_DB_URL
    with psycopg.connect(_SUPERDB_URL, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {_TEST_DB} WITH (FORCE)")


def _doc(conn):
    doc_id = uuid.uuid4()
    conn.execute("INSERT INTO documents (id, external_id, s3_key, status) VALUES (%s,%s,%s,'draft')",
                 (doc_id, f"ext-{doc_id}", f"documents/{doc_id}.pdf"))
    return doc_id


def test_new_jobs_default_to_nightly_not_awaiting(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        row = conn.execute("INSERT INTO ingestion_jobs (document_id) VALUES (%s) "
                           "RETURNING parse_mode, awaiting_batch", (d,)).fetchone()
    assert row == ("nightly", False)


def test_parse_mode_is_constrained(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO ingestion_jobs (document_id, parse_mode) VALUES (%s,'later')", (d,))


def test_one_row_per_page_of_one_source_file(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        ins = ("INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key) "
               "VALUES (%s,'h',1,'k')")
        conn.execute(ins, (d,))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(ins, (d,))


def test_page_rows_go_with_their_document(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        conn.execute("INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key) "
                     "VALUES (%s,'h',1,'k')", (d,))
        conn.execute("DELETE FROM documents WHERE id=%s", (d,))
        assert conn.execute("SELECT count(*) FROM parse_pages WHERE document_id=%s", (d,)).fetchone()[0] == 0


def test_page_status_and_method_are_constrained(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key, status) "
                         "VALUES (%s,'h',2,'k','lost')", (d,))


def test_document_texts_has_parse_notes(db):
    with psycopg.connect(db) as conn:
        cols = {r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='document_texts'")}
    assert "parse_notes" in cols


def test_batch_status_is_constrained(db):
    with psycopg.connect(db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO parse_batches (eastern_date, status) VALUES (current_date, 'lost')")
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pages_schema_db.py -v`
Expected: FAIL. The columns and tables do not exist (`UndefinedColumn` / `UndefinedTable`).

- [ ] **Step 3: Write the migration** `src/db/migrations/1797000000000-ParsePages.ts`:

```ts
import { MigrationInterface, QueryRunner } from 'typeorm'

/**
 * Page store and nightly batch parse
 * (docs/superpowers/specs/2026-12-10-large-doc-nightly-batch-parse-design.md).
 *
 * parse_pages: one row per non-blank page of one source file (content_hash),
 * written by the Python worker. Status: pending (not yet parsed), submitted (in
 * an OpenRouter batch), returned (batch answered; the worker finishes it),
 * done, fallback (the page's own text layer). Rows survive a failed parse, so
 * only unfinished pages are paid for again.
 *
 * parse_batches: one row per OpenRouter batch the worker submits.
 *
 * ingestion_jobs.parse_mode: nightly (default) | immediate.
 * ingestion_jobs.awaiting_batch: set only by the worker's queue.defer; the
 * claim skips such jobs. Cleared by the collector, the kill-switch release,
 * the 30h rule, and an admin "Re-ingest now".
 *
 * document_texts.parse_notes: which pages took the image / split / fallback
 * path or were flagged low_quality. NULL means no notes.
 */
export class Migration1797000000000 implements MigrationInterface {
  name = 'Migration1797000000000'

  public async up(q: QueryRunner): Promise<void> {
    await q.query(`
      CREATE TABLE parse_batches (
        id                  uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        openrouter_batch_id text UNIQUE,
        eastern_date        date NOT NULL,
        status              text NOT NULL DEFAULT 'submitting',
        request_count       integer NOT NULL DEFAULT 0,
        billed_cost         numeric,
        error               text,
        created_at          timestamptz NOT NULL DEFAULT now(),
        submitted_at        timestamptz,
        completed_at        timestamptz,
        CONSTRAINT chk_parse_batches_status CHECK (status IN
          ('submitting', 'submitted', 'collected', 'empty', 'abandoned', 'orphaned'))
      )`)
    await q.query(
      `CREATE INDEX idx_parse_batches_open ON parse_batches (status)
         WHERE status IN ('submitting', 'submitted')`,
    )
    await q.query(`CREATE INDEX idx_parse_batches_date ON parse_batches (eastern_date)`)
    await q.query(`
      CREATE TABLE parse_pages (
        id               uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        document_id      uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        content_hash     text NOT NULL,
        page_number      integer NOT NULL,
        status           text NOT NULL DEFAULT 'pending',
        method           text,
        text             text,
        finish           text,
        attempts         integer NOT NULL DEFAULT 0,
        error            text,
        batch_id         uuid REFERENCES parse_batches(id) ON DELETE SET NULL,
        held_by_cap      boolean NOT NULL DEFAULT false,
        s3_key           text NOT NULL,
        oversized        boolean NOT NULL DEFAULT false,
        layer_chars      integer NOT NULL DEFAULT 0,
        quality          numeric,
        flags            jsonb NOT NULL DEFAULT '[]'::jsonb,
        input_tokens     integer,
        output_tokens    integer,
        reasoning_tokens integer,
        cost             numeric,
        created_at       timestamptz NOT NULL DEFAULT now(),
        updated_at       timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_parse_pages_page UNIQUE (document_id, content_hash, page_number),
        CONSTRAINT chk_parse_pages_status CHECK (status IN
          ('pending', 'submitted', 'returned', 'done', 'fallback')),
        CONSTRAINT chk_parse_pages_method CHECK (method IS NULL OR method IN
          ('pdf', 'image', 'split', 'text_layer'))
      )`)
    await q.query(
      `CREATE INDEX idx_parse_pages_open ON parse_pages (status)
         WHERE status IN ('pending', 'submitted', 'returned')`,
    )
    await q.query(`CREATE INDEX idx_parse_pages_batch ON parse_pages (batch_id)`)
    await q.query(
      `ALTER TABLE ingestion_jobs ADD COLUMN parse_mode text NOT NULL DEFAULT 'nightly'`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs ADD CONSTRAINT chk_ingestion_jobs_parse_mode
         CHECK (parse_mode IN ('nightly', 'immediate'))`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs ADD COLUMN awaiting_batch boolean NOT NULL DEFAULT false`,
    )
    await q.query(`ALTER TABLE document_texts ADD COLUMN parse_notes jsonb`)
  }

  public async down(q: QueryRunner): Promise<void> {
    await q.query(`ALTER TABLE document_texts DROP COLUMN IF EXISTS parse_notes`)
    await q.query(`ALTER TABLE ingestion_jobs DROP COLUMN IF EXISTS awaiting_batch`)
    await q.query(
      `ALTER TABLE ingestion_jobs DROP CONSTRAINT IF EXISTS chk_ingestion_jobs_parse_mode`,
    )
    await q.query(`ALTER TABLE ingestion_jobs DROP COLUMN IF EXISTS parse_mode`)
    await q.query(`DROP TABLE IF EXISTS parse_pages`)
    await q.query(`DROP TABLE IF EXISTS parse_batches`)
  }
}
```

- [ ] **Step 4: Map the two columns** in `src/db/entities/IngestionJob.entity.ts`, after `attempts`:

```ts
  /** nightly (default): parsed in the midnight-Eastern batch; immediate: real time. */
  @Column('text', { name: 'parse_mode', default: 'nightly' })
  parseMode!: 'nightly' | 'immediate'

  /** Set only by the worker (queue.defer); the claim skips such jobs. */
  @Column('boolean', { name: 'awaiting_batch', default: false })
  awaitingBatch!: boolean
```

- [ ] **Step 5: Run the test**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pages_schema_db.py -v`
Expected: 7 PASS.

- [ ] **Step 6: Check that migration down then up round-trips** on the local DB

Run: `npm run migration:run`, then `npm run migration:revert`, then `npm run migration:run`
Expected: each exits 0.

- [ ] **Step 7: Commit**

```bash
git add src/db/migrations/1797000000000-ParsePages.ts src/db/entities/IngestionJob.entity.ts search-service/tests/test_parse_pages_schema_db.py
git commit -m "feat(db): parse_pages, parse_batches, job parse_mode/awaiting_batch, parse_notes"
```

### Task A4: Page rendering and text layer (`render.py`)

**Files:**
- Create: `search-service/worker/parsing/render.py`
- Modify: `search-service/worker/parsing/policy.py` (constants only, here; the version bump is Task C1)
- Test: `search-service/tests/test_parse_render.py`

- [ ] **Step 1: Add the image constants** to `policy.py`, under `MAX_PAGE_PDF_BYTES`. They are not in `fingerprint()` yet; Task C1 adds them with the p4 bump.

```python
# Image path (spec 4.2 steps 2 and 4). OpenRouter batch caps an image at 5 MiB
# decoded; the long edge is confirmed by probe 5.4.4.
IMAGE_LONG_EDGE_PX = 2000
IMAGE_MAX_BYTES = 5 * 1024 * 1024
# Each half of a split page extends past the middle by this share of the page
# height, so a line cut by the middle appears whole in one half.
SPLIT_OVERLAP = 0.06
```

- [ ] **Step 2: Write the failing tests** `search-service/tests/test_parse_render.py`:

```python
import io

from PIL import Image

from tests.test_parse_pages import _pdf
from worker.parsing import pages, policy, render


def _one_page(kind="text") -> bytes:
    return pages.split_pages(_pdf(kind))[0].pdf


def test_render_is_a_jpeg_with_the_configured_long_edge():
    img = Image.open(io.BytesIO(render.render(_one_page())))
    assert img.format == "JPEG"
    assert max(img.size) == policy.IMAGE_LONG_EDGE_PX


def test_halves_overlap_and_are_rendered_at_full_resolution():
    top = Image.open(io.BytesIO(render.render(_one_page(), part="top")))
    bottom = Image.open(io.BytesIO(render.render(_one_page(), part="bottom")))
    assert max(top.size) == policy.IMAGE_LONG_EDGE_PX
    assert top.size == bottom.size
    # A square 300x300 page: each half covers 0.5 + SPLIT_OVERLAP/2 of the height.
    w, h = top.size
    assert abs(h / w - (0.5 + policy.SPLIT_OVERLAP / 2)) < 0.01


def test_render_respects_the_byte_cap(monkeypatch):
    monkeypatch.setattr(policy, "IMAGE_MAX_BYTES", 200)
    import pytest
    with pytest.raises(render.RenderError):
        render.render(_one_page("drawing"))


def test_text_layer_reads_the_page_text():
    assert "Emissions fell 4.5 percent" in render.text_layer(_one_page())


def test_text_layer_of_garbage_is_empty_not_an_error():
    assert render.text_layer(b"not a pdf") == ""
```

- [ ] **Step 3: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_render.py -v`
Expected: FAIL with `ImportError: cannot import name 'render'`.

- [ ] **Step 4: Write `worker/parsing/render.py`**

```python
"""The image path and the text layer, both through pdfium.

render(): a single-page PDF as a JPEG whose long edge is IMAGE_LONG_EDGE_PX,
either the whole page or its top/bottom part (spec 4.2 steps 2 and 4). A half
is rendered at full resolution, not cut from a whole-page image, so a split
page gives the model twice the pixels per line.

text_layer(): the page's own text layer, as the evaluation reads it
(evaluation/parser-eval/score_text_layer.py). It is the fallback text (spec 4.2
step 5) and the quality check's reference.
"""
import io

import pypdfium2 as pdfium

from worker.parsing import policy


class RenderError(RuntimeError):
    """The page cannot be rendered within the image limits."""


def _encode(img) -> bytes:
    for quality in (90, 80, 70, 60, 50):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= policy.IMAGE_MAX_BYTES:
            return buf.getvalue()
    raise RenderError(f"page image exceeds {policy.IMAGE_MAX_BYTES} bytes even at JPEG quality 50")


def render(pdf: bytes, part: str | None = None) -> bytes:
    """JPEG of the page, or of its 'top' / 'bottom' part (with overlap)."""
    try:
        page = pdfium.PdfDocument(pdf)[0]
        w, h = page.get_size()
        if part is None:
            crop, span_h = (0, 0, 0, 0), h
        else:
            keep = h * (0.5 + policy.SPLIT_OVERLAP / 2)
            cut = h - keep
            # crop = amount cut off (left, bottom, right, top), in PDF units
            crop = (0, cut, 0, 0) if part == "top" else (0, 0, 0, cut)
            span_h = keep
        scale = policy.IMAGE_LONG_EDGE_PX / max(w, span_h)
        img = page.render(scale=scale, crop=crop).to_pil().convert("RGB")
    except RenderError:
        raise
    except Exception as exc:  # noqa: BLE001: a damaged page is a render failure, not a crash
        raise RenderError(f"pdfium could not render the page: {type(exc).__name__}") from exc
    return _encode(img)


def text_layer(pdf: bytes) -> str:
    try:
        return pdfium.PdfDocument(pdf)[0].get_textpage().get_text_range() or ""
    except Exception:  # noqa: BLE001: no readable layer = no fallback text
        return ""
```

- [ ] **Step 5: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_render.py -v`
Expected: 5 PASS. If the long-edge assertion is off by one pixel (pdfium rounds), change both assertions to `abs(max(img.size) - policy.IMAGE_LONG_EDGE_PX) <= 1`, not the code.

- [ ] **Step 6: Commit**

```bash
git add search-service/worker/parsing/render.py search-service/worker/parsing/policy.py search-service/tests/test_parse_render.py
git commit -m "feat(parse): render pages and halves to JPEG; page text layer via pdfium"
```

---

# Part B — Probe (spec 5.4). Gate: nothing in Parts C–F is merged until this is recorded.

### Task B1: Probe script

**Files:**
- Create: `search-service/scripts/probe_parse_batch.py`
- Test: `search-service/tests/test_probe_parse_batch.py`

The probe is an operator tool: four subcommands, each printing one JSON object. Only its pure helpers are unit-tested.

- [ ] **Step 1: Write the failing tests** `search-service/tests/test_probe_parse_batch.py`:

```python
from scripts import probe_parse_batch as probe


def test_repetition_score_finds_a_looping_tail():
    looping = "intro line\n" + "| 1 | 2 | 3 |\n" * 400
    assert probe.repetition(looping) > 0.8
    assert probe.repetition("\n".join(f"line {i}" for i in range(400))) < 0.1


def test_batch_body_puts_routing_before_requests():
    body = probe.batch_body("anthropic/claude-sonnet-5.5", [{"custom_id": "a", "body": {}}])
    assert list(body) == ["endpoint", "model", "provider", "completion_window", "requests"]
    assert body["endpoint"] == "/v1/messages"
    assert body["provider"] == {"only": ["anthropic"], "allow_fallbacks": False}


def test_item_uses_the_policy_prompt_budget_and_effort():
    from worker.parsing import policy
    item = probe.item("x", {"type": "url", "url": "https://example/p.pdf"})
    content = item["body"]["messages"][0]["content"]
    assert content[0] == {"type": "document", "source": {"type": "url", "url": "https://example/p.pdf"}}
    assert content[1] == {"type": "text", "text": policy.PROMPT}
    assert item["body"]["max_tokens"] == policy.MAX_TOKENS
    assert item["body"]["output_config"] == {"effort": policy.EFFORT}
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_probe_parse_batch.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'scripts.probe_parse_batch'`.

- [ ] **Step 3: Write `search-service/scripts/probe_parse_batch.py`**

```python
"""Probe OpenRouter batch and the page ladder before building on them (spec 5.4).

Every subcommand prints one JSON object to record in
docs/research/<date>-parse-batch-probe.md. The key comes from the environment
(OPENROUTER_API_KEY); use scripts/with-worker-key.sh, never paste a key.

  batch-submit  --pdf PAGE.pdf --url PRESIGNED_URL   two items: url + inline base64
  batch-status  --id BATCH_ID                        status, request counts, usage
  batch-results --id BATCH_ID                        each item's body shape and fields
  length        --pdf DOC.pdf --page N               real-time call: finish, tokens, repetition
  oversized     --pdf DOC.pdf --page N               page bytes, rendered JPEG size, a parse of the image

Spend: batch-submit = 2 pages; length/oversized = 1 page each (up to 64k output tokens).
"""
import argparse
import base64
import collections
import json
import sys

import requests

from app.config import get_settings
from worker.parsing import pages, policy, render

BATCHES = "https://openrouter.ai/api/v1/batches"
CHAT = "https://openrouter.ai/api/v1/chat/completions"


def repetition(text: str) -> float:
    """Share of the last 200 non-empty lines that repeat an earlier line in that window."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][-200:]
    if not lines:
        return 0.0
    counts = collections.Counter(lines)
    return sum(c - 1 for c in counts.values()) / len(lines)


def item(custom_id: str, source: dict, kind: str = "document") -> dict:
    return {"custom_id": custom_id, "body": {
        "max_tokens": policy.MAX_TOKENS,
        "output_config": {"effort": policy.EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": kind, "source": source},
            {"type": "text", "text": policy.PROMPT}]}]}}


def batch_body(route: str, items: list) -> dict:
    # Order matters: OpenRouter rejects routing fields after `requests`.
    return {"endpoint": "/v1/messages", "model": route, "provider": policy.PROVIDER,
            "completion_window": "24h", "requests": items}


def _headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().openrouter_api_key.get_secret_value()}"}


def _page(path: str, number: int) -> pages.SourcePage:
    with open(path, "rb") as f:
        return pages.split_pages(f.read())[number - 1]


def _summarize_body(body: dict) -> dict:
    """Shape of a result body without its text: keys, model, stop reason, usage."""
    content = body.get("content") or []
    text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return {"keys": sorted(body), "model": body.get("model"), "stop_reason": body.get("stop_reason"),
            "usage": body.get("usage"), "text_chars": len(text), "text_head": text[:200]}


def cmd_batch_submit(a) -> dict:
    with open(a.pdf, "rb") as f:
        pdf = f.read()
    inline = {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(pdf).decode()}
    items = [item("probe-url", {"type": "url", "url": a.url}), item("probe-inline", inline)]
    r = requests.post(BATCHES, headers=_headers(),
                      json=batch_body(get_settings().parse_batch_route, items), timeout=120)
    return {"http": r.status_code, "body": r.json() if r.content else None}


def cmd_batch_status(a) -> dict:
    r = requests.get(f"{BATCHES}/{a.id}", headers=_headers(), timeout=60)
    body = r.json()
    body.pop("results", None)
    return {"http": r.status_code, "body": body}


def cmd_batch_results(a) -> dict:
    r = requests.get(f"{BATCHES}/{a.id}/results", headers=_headers(), timeout=120)
    raw = r.json()
    data = raw.get("data", raw if isinstance(raw, list) else [])
    out = []
    for it in data:
        resp = it.get("response") or {}
        out.append({"custom_id": it.get("custom_id"), "item_keys": sorted(it),
                    "status_code": resp.get("status_code"), "error": it.get("error"),
                    "body": _summarize_body(resp.get("body") or {})})
    return {"http": r.status_code, "envelope_keys": sorted(raw) if isinstance(raw, dict) else "list",
            "items": out}


def _chat(body: dict, timeout: float) -> dict:
    r = requests.post(CHAT, headers=_headers(), json=body, timeout=timeout)
    b = r.json()
    choice = (b.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    usage = b.get("usage") or {}
    return {"http": r.status_code, "model": b.get("model"), "provider": b.get("provider"),
            "finish": choice.get("native_finish_reason") or choice.get("finish_reason"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            "cost": usage.get("cost"), "text_chars": len(text),
            "repetition": round(repetition(text), 3), "text_tail": text[-400:]}


def cmd_length(a) -> dict:
    p = _page(a.pdf, a.page)
    route = get_settings().parse_openrouter_model
    return {"page": a.page, "layer_chars": p.layer_chars,
            "at_24k": _chat(policy.openrouter_body(route, p.pdf), 300),
            "at_retry_budget": _chat(policy.openrouter_body(route, p.pdf, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS),
                                     policy.LENGTH_RETRY_TIMEOUT_S) if a.retry else None}


def cmd_oversized(a) -> dict:
    p = _page(a.pdf, a.page)
    img = render.render(p.pdf)
    route = get_settings().parse_openrouter_model
    return {"page": a.page, "page_pdf_bytes": len(p.pdf), "layer_chars": p.layer_chars,
            "jpeg_bytes": len(img), "parse": _chat(policy.openrouter_image_body(route, img), 300)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("batch-submit"); s.add_argument("--pdf", required=True); s.add_argument("--url", required=True)
    s = sub.add_parser("batch-status"); s.add_argument("--id", required=True)
    s = sub.add_parser("batch-results"); s.add_argument("--id", required=True)
    s = sub.add_parser("length"); s.add_argument("--pdf", required=True); s.add_argument("--page", type=int, required=True)
    s.add_argument("--retry", action="store_true", help="also try the larger retry budget")
    s = sub.add_parser("oversized"); s.add_argument("--pdf", required=True); s.add_argument("--page", type=int, required=True)
    a = ap.parse_args(argv)
    fn = {"batch-submit": cmd_batch_submit, "batch-status": cmd_batch_status,
          "batch-results": cmd_batch_results, "length": cmd_length, "oversized": cmd_oversized}[a.cmd]
    json.dump(fn(a), sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

`cmd_length` and `cmd_oversized` use `policy.LENGTH_RETRY_*`, `openrouter_body(..., max_tokens=)` and `openrouter_image_body`, which Task C1 adds. **Do Task C1 before running those two subcommands.** `batch-*` and the unit tests above need nothing from C1.

- [ ] **Step 4: Run to verify the tests pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_probe_parse_batch.py -v`
Expected: 3 PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/scripts/probe_parse_batch.py search-service/tests/test_probe_parse_batch.py
git commit -m "feat(parse): probe script for OpenRouter batch and the page ladder"
```

### Task B2: Run the probe and record decisions (operator task, needs AWS and the WRI key)

This task spends about $2–5 and needs: AWS credentials for production read (S3 `askwri-data`, RDS via `with-remote-env.sh`), and the WRI OpenRouter key via `scripts/with-worker-key.sh` (read that script's header for its usage first). **Ask the user before spending.**

- [ ] **Step 1: Find the 7 leftover documents' ids and keys** (read-only)

Run: `./scripts/with-remote-env.sh production psql -X -c "SELECT d.id, d.external_id, d.s3_key, d.status FROM documents d JOIN document_texts t ON t.document_id = d.id WHERE t.parse_backend = 'mistral' ORDER BY d.external_id"`
Expected: 8 rows (7 leftovers and 1 withdrawn row stamped `+gs300`). Record them.

- [ ] **Step 2: Download the 7 PDFs** to `~/askwri-parse-probe-2026-12/` (outside the repo), one `aws s3 cp s3://askwri-data/<s3_key> ~/askwri-parse-probe-2026-12/` per document.

- [ ] **Step 3: Probe 5.4.1/5.4.2, transport and response shape.** Upload one ordinary page of 59A to a probe key, presign it, then submit:
  - `aws s3 cp <one-page.pdf> s3://askwri-data/derived/parse-pages/probe/p1.pdf`. Make the one-page PDF with `./venv/bin/python -c "from worker.parsing import pages; import sys; open(sys.argv[2],'wb').write(pages.split_pages(open(sys.argv[1],'rb').read())[0].pdf)" <59A.pdf> <one-page.pdf>`.
  - `aws s3 presign s3://askwri-data/derived/parse-pages/probe/p1.pdf --expires-in 172800`
  - `./scripts/with-worker-key.sh production ./search-service/venv/bin/python -m scripts.probe_parse_batch batch-submit --pdf <one-page.pdf> --url '<presigned>'` (from `search-service/`; adapt to the wrapper's actual usage)
  - Poll `batch-status --id <id>` every 10 minutes until it is terminal, then `batch-results --id <id>`.

  Record:
  - whether the url item and the inline item each succeeded (an inline failure means "inline files not enabled");
  - the result envelope keys and pagination field names;
  - each item body's `model` string, `stop_reason`, and the `usage` keys;
  - the batch object's `usage.cost`, `request_counts` and `created_at` fields.

  Also re-run batch-submit with a presigned URL made from **ECS-task-role-like temporary credentials** (`aws sts assume-role` into the worker's task role if your identity is allowed to; otherwise record "untested"). This shows whether a URL signed with expiring credentials survives until the batch runs.

- [ ] **Step 4: Probe 5.4.3, the `length` diagnosis.** For each #570 length page (173A p263; 2017_en-performance… p6 and p7), run `length --pdf <file> --page <n> --retry`. Record finish, completion_tokens, reasoning_tokens, repetition, and the last 400 characters of each run.

- [ ] **Step 5: Probe 5.4.4, oversized pages.** For each page over 22MB in the 4 oversized documents (find them: `./venv/bin/python -c "from worker.parsing import pages,policy; import sys; [print(p.number, len(p.pdf)) for p in pages.split_pages(open(sys.argv[1],'rb').read()) if len(p.pdf) > policy.MAX_PAGE_PDF_BYTES]" <file>`), run `oversized --pdf <file> --page <n>`. Record page_pdf_bytes, jpeg_bytes, finish, and a by-eye comparison of the output with the page.

- [ ] **Step 6: Probe 5.4.5, the split.** On the densest length page, call the real-time endpoint on the `top` and `bottom` images (`render.render(pdf, part=...)` with `policy.openrouter_image_body(route, img, part=...)`, using `_chat` from the probe in a Python shell). Check by eye that no table row is lost or duplicated across the join.

- [ ] **Step 7: Write `docs/research/2026-12-<dd>-parse-batch-probe.md`** with the JSON outputs (text heads and tails only, no full transcriptions) and this decision table, filled in:

| Decision | Setting / code | Rule |
|---|---|---|
| File transport | `PARSE_BATCH_FILE_TRANSPORT` default in `app/config.py` | `inline` if the inline item succeeded, else `url` |
| URL signing identity | runbook note (Task F1) | If temporary-credential URLs failed, the worker presigns with a dedicated IAM user's key (Secrets Manager); file that as a blocking infra task |
| Batch model slug | `parse_batch_route` default | The plain slug if accepted; `anthropic/claude-sonnet-5.5:batch` if the plain one was rejected |
| Served-model check | `batch._served_ok` (Task D6) | Accepts the exact `model` strings the probe saw |
| Result pagination keys | `batch_client.results` (Task D3) | The envelope's list key and cursor key as observed |
| Effort honoured | parity gate (Task F2) | Batch output_tokens median within 15% of real time |
| Length strategy | `PARSE_LENGTH_RETRY` default | `true` if the retry budget finished the page; `false` if output repeated (repetition > 0.5) |
| Image long edge | `policy.IMAGE_LONG_EDGE_PX` | Keep 2000 unless the oversized parses were unreadable |

- [ ] **Step 8: Apply the decisions** (one-line edits to the defaults named above), run `cd search-service && ./venv/bin/python -m pytest tests/test_config.py tests/test_model_pins.py -v` (PASS), and commit:

```bash
git add docs/research/ search-service/app/config.py search-service/worker/parsing/policy.py
git commit -m "research(parse): batch and ladder probe; settings set from its results"
```

---

# Part C — The page pipeline (real time; ships on its own with the batch off)

### Task C1: Policy p4

**Files:**
- Modify: `search-service/worker/parsing/policy.py`
- Modify: `search-service/tests/test_parse_policy.py`

- [ ] **Step 1: Write the failing tests.** Append to `tests/test_parse_policy.py`:

```python
JPEG = b"\xff\xd8\xff fake jpeg"


def test_retry_budget_is_larger_and_slower_than_the_first_try():
    assert policy.LENGTH_RETRY_MAX_TOKENS > policy.MAX_TOKENS
    assert policy.LENGTH_RETRY_TIMEOUT_S > 300


def test_pdf_body_takes_a_budget():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS)
    assert o["max_tokens"] == policy.LENGTH_RETRY_MAX_TOKENS
    assert policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)["max_tokens"] == policy.MAX_TOKENS


def test_image_body_same_policy_no_pdf_plugin():
    o = policy.openrouter_image_body("anthropic/claude-sonnet-5.5", JPEG)
    content = o["messages"][0]["content"]
    assert [p["type"] for p in content] == ["image_url", "text"]
    assert content[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert content[1]["text"] == policy.PROMPT
    assert o["provider"] == policy.PROVIDER and o["reasoning"] == {"effort": policy.EFFORT}
    assert "plugins" not in o


def test_split_halves_say_which_half_they_are():
    top = policy.openrouter_image_body("r", JPEG, part="top")["messages"][0]["content"][1]["text"]
    bottom = policy.openrouter_image_body("r", JPEG, part="bottom")["messages"][0]["content"][1]["text"]
    assert top.startswith(policy.PROMPT) and "TOP part" in top
    assert bottom.startswith(policy.PROMPT) and "BOTTOM part" in bottom


def test_batch_params_match_the_real_time_policy():
    src = {"type": "url", "url": "https://example/p.pdf"}
    b = policy.batch_message_params(src)
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    assert b["max_tokens"] == o["max_tokens"] == policy.MAX_TOKENS
    assert b["output_config"] == {"effort": policy.EFFORT}
    assert b["messages"][0]["content"] == [{"type": "document", "source": src},
                                           {"type": "text", "text": policy.PROMPT}]
    assert "model" not in b and "temperature" not in b and "thinking" not in b


def test_ladder_constants_are_fingerprinted(monkeypatch):
    before = policy.fingerprint()
    for name, value in [("LENGTH_RETRY_MAX_TOKENS", 1), ("IMAGE_LONG_EDGE_PX", 1),
                        ("IMAGE_MAX_BYTES", 1), ("SPLIT_OVERLAP", 0.5)]:
        monkeypatch.setattr(policy, name, value)
        assert policy.fingerprint() != before, name
        monkeypatch.undo()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_policy.py -v`
Expected: the new tests FAIL (`AttributeError: … LENGTH_RETRY_MAX_TOKENS`, `unexpected keyword argument 'max_tokens'`).

- [ ] **Step 3: Implement.** In `policy.py`:

  1. Set `POLICY_VERSION = "p4"`, and add to the module docstring's list of things that need a bump: "the ladder constants (LENGTH_RETRY_*, IMAGE_*, SPLIT_OVERLAP, PART_NOTE)".
  2. Under `EFFORT`, add:

```python
# finish=length (spec 4.2 step 3): one retry at this budget, with this timeout,
# before the page is split. Only when settings.parse_length_retry is on.
LENGTH_RETRY_MAX_TOKENS = 64000
LENGTH_RETRY_TIMEOUT_S = 900.0

# Appended to the prompt for each half of a split page (spec 4.2 step 4).
PART_NOTE = {
    "top": ("This image is the TOP part of the page; the bottom part is sent "
            "separately. Transcribe only what is visible here. A line cut at the "
            "lower edge also appears in the other part; transcribe it only if it "
            "is complete here."),
    "bottom": ("This image is the BOTTOM part of the page; the top part was sent "
               "separately. Transcribe only what is visible here. A line cut at the "
               "upper edge also appears in the other part; transcribe it only if "
               "it is complete here."),
}


def prompt(part: str | None = None) -> str:
    return PROMPT if part is None else f"{PROMPT}\n\n{PART_NOTE[part]}"
```

  3. Replace `openrouter_body` and add the two new builders:

```python
def openrouter_body(route: str, pdf: bytes, max_tokens: int = MAX_TOKENS) -> dict:
    """Chat Completions body for one page as a PDF."""
    return {
        "model": route,
        "max_tokens": max_tokens,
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


def openrouter_image_body(route: str, image: bytes, part: str | None = None,
                          max_tokens: int = MAX_TOKENS) -> dict:
    """Chat Completions body for one page (or half page) as a JPEG (render.py).
    Same model, routing, effort and prompt as the PDF body; no PDF plugin."""
    return {
        "model": route,
        "max_tokens": max_tokens,
        "reasoning": {"effort": EFFORT},
        "provider": PROVIDER,
        "usage": {"include": True},
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}},
            {"type": "text", "text": prompt(part)},
        ]}],
    }


def batch_message_params(source: dict) -> dict:
    """/v1/messages body for one page in an OpenRouter batch (worker/parsing/batch.py).
    `source` is an Anthropic document source: {"type": "url", "url": ...} or
    {"type": "base64", "media_type": "application/pdf", "data": ...}. The model
    and provider pin are set once for the whole batch, not per item."""
    return {
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": "document", "source": source},
            {"type": "text", "text": PROMPT},
        ]}],
    }
```

  4. In `fingerprint()`, extend `material` with:

```python
        "length_retry_max_tokens": LENGTH_RETRY_MAX_TOKENS,
        "length_retry_timeout_s": LENGTH_RETRY_TIMEOUT_S,
        "image_long_edge_px": IMAGE_LONG_EDGE_PX,
        "image_max_bytes": IMAGE_MAX_BYTES,
        "split_overlap": SPLIT_OVERLAP,
        "part_note": PART_NOTE,
```

- [ ] **Step 4: Pin p4.** Run: `cd search-service && ./venv/bin/python -c "from worker.parsing import policy; print(policy.fingerprint())"`. Add the printed value to `PINNED` in `tests/test_parse_policy.py` as `"p4": "<value>",` with the comment `# p4: page ladder (retry budget, image path, split halves)`.

- [ ] **Step 5: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_policy.py tests/test_parse_render.py -v`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add search-service/worker/parsing/policy.py search-service/tests/test_parse_policy.py
git commit -m "feat(parse): policy p4 — retry budget, image and batch request builders"
```

### Task C2: Transport only: `openrouter.request()`

**Files:**
- Modify: `search-service/worker/parsing/openrouter.py` (rewrite)
- Modify: `search-service/tests/test_parse_openrouter.py` (rewrite: transport tests only; page-level tests move to `test_parse_ladder.py` in C4, document tests to `test_parse_document.py` in C8)

- [ ] **Step 1: Write the new test file** `tests/test_parse_openrouter.py`, replacing its contents:

```python
import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, openrouter, policy

ROUTE = "anthropic/claude-sonnet-5.5"
BODY = policy.openrouter_body(ROUTE, b"%PDF-page")


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = str(body)

    def json(self):
        return self._body


def ok(text, finish="end_turn", model=ROUTE, provider="Anthropic", cost=0.02,
       completion=100, reasoning=10):
    return Resp(200, {"model": model, "provider": provider,
                      "usage": {"cost": cost, "prompt_tokens": 900, "completion_tokens": completion,
                                "completion_tokens_details": {"reasoning_tokens": reasoning}},
                      "choices": [{"finish_reason": "stop", "native_finish_reason": finish,
                                   "message": {"content": text}}]})


class FakeAPI:
    def __init__(self, *responses):
        self.responses, self.bodies, self.headers, self.timeouts = list(responses), [], [], []

    def post(self, url, headers=None, json=None, timeout=None):
        assert url == openrouter.API
        self.bodies.append(json)
        self.headers.append(headers)
        self.timeouts.append(timeout)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                    parse_page_attempts=3)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(openrouter.time, "sleep", lambda s: None)


def install(monkeypatch, *responses):
    api = FakeAPI(*responses)
    monkeypatch.setattr(openrouter.requests, "post", api.post)
    return api


def test_sends_the_body_with_the_real_key_and_returns_an_attempt(monkeypatch, settings):
    api = install(monkeypatch, ok("# Title"))
    a = openrouter.request(settings, BODY)
    assert (a.text, a.finish, a.cost) == ("# Title", "stop", 0.02)
    assert (a.input_tokens, a.output_tokens, a.reasoning_tokens) == (900, 100, 10)
    assert api.bodies[0] == BODY
    assert api.headers[0]["Authorization"] == "Bearer sk-or-test"
    assert api.timeouts[0] == settings.parse_page_timeout_s


def test_timeout_override(monkeypatch, settings):
    api = install(monkeypatch, ok("t"))
    openrouter.request(settings, BODY, timeout=900.0)
    assert api.timeouts[0] == 900.0


@pytest.mark.parametrize("native,finish", [("end_turn", "stop"), ("stop_sequence", "stop"),
                                           ("max_tokens", "length"), ("refusal", "refusal")])
def test_finish_is_mapped_and_returned_not_raised(monkeypatch, settings, native, finish):
    install(monkeypatch, ok("x", finish=native))
    assert openrouter.request(settings, BODY).finish == finish


def test_retries_429_then_succeeds(monkeypatch, settings):
    install(monkeypatch, Resp(429, headers={"Retry-After": "1"}), ok("text"))
    assert openrouter.request(settings, BODY).text == "text"


def test_network_error_then_success(monkeypatch, settings):
    install(monkeypatch, openrouter.requests.ConnectionError("reset"), ok("text"))
    assert openrouter.request(settings, BODY).text == "text"


def test_non_json_200_is_transient(monkeypatch, settings):
    class BadJson(Resp):
        def json(self):
            raise ValueError("expecting value")
    install(monkeypatch, BadJson(200), ok("recovered"))
    assert openrouter.request(settings, BODY).text == "recovered"


def test_exhausted_transient_raises_transient_not_a_page_problem(monkeypatch, settings):
    install(monkeypatch, Resp(503), Resp(503), Resp(503))
    with pytest.raises(openrouter.TransientParseError, match="503"):
        openrouter.request(settings, BODY)


def test_no_backoff_after_the_last_attempt(monkeypatch):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_page_attempts=2)
    sleeps = []
    monkeypatch.setattr(openrouter.time, "sleep", sleeps.append)
    install(monkeypatch, Resp(503), Resp(503))
    with pytest.raises(openrouter.TransientParseError):
        openrouter.request(s, BODY)
    assert len(sleeps) <= 1


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_non_retryable_status_is_fatal_at_once(monkeypatch, settings, status):
    api = install(monkeypatch, Resp(status, {"error": {"message": "no"}}), ok("never"))
    with pytest.raises(openrouter.FatalParseError):
        openrouter.request(settings, BODY)
    assert len(api.bodies) == 1


def test_fatal_error_never_carries_the_upstream_body(monkeypatch, settings):
    secret = "sk-or-fake-leaked-credential-12345"
    install(monkeypatch, Resp(400, {"error": {"message": "no"}, "echo": secret}))
    with pytest.raises(openrouter.FatalParseError) as exc:
        openrouter.request(settings, BODY)
    assert "no" in str(exc.value) and secret not in str(exc.value)


def test_another_provider_or_model_is_fatal_and_reports_its_cost(monkeypatch, settings):
    install(monkeypatch, ok("t", provider="SomeHost", cost=0.02))
    with pytest.raises(openrouter.FatalParseError, match="provider") as exc:
        openrouter.request(settings, BODY)
    assert exc.value.cost == 0.02
    install(monkeypatch, ok("t", model="anthropic/claude-sonnet-5"))
    with pytest.raises(openrouter.FatalParseError, match="served"):
        openrouter.request(settings, BODY)


def test_missing_key_refuses_to_start():
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("")))
    document.check_parse_config(Settings(parse_backend="pypdf"))


def test_model_route_mismatch_refuses_to_start():
    with pytest.raises(SystemExit, match="PARSE_MODEL.*PARSE_OPENROUTER_MODEL"):
        document.check_parse_config(
            Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                     parse_model="claude-sonnet-5-5", parse_openrouter_model="anthropic/claude-sonnet-4"))


def test_default_model_pair_passes_the_config_check():
    document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test")))
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_openrouter.py -v`
Expected: FAIL with `AttributeError: module 'worker.parsing.openrouter' has no attribute 'request'`.

- [ ] **Step 3: Rewrite `worker/parsing/openrouter.py`**

```python
"""One page request through OpenRouter, pinned to Anthropic's first-party endpoint.

  transient (408/409/429/5xx, network, a 200 with a non-JSON body): back off
    (honouring Retry-After) and retry, up to settings.parse_page_attempts; then
    TransientParseError.
  fatal (any other non-200; a response served by another model or provider):
    FatalParseError at once. Retrying a bad key or an empty credit balance
    repeats the failure, and a page from another model breaks consistency.
  A 200 comes back as an Attempt whatever its finish. Whether a truncated,
  refused or empty page can be stored is the ladder's decision (ladder.py).
Both errors carry `cost`, the billed spend they did not return text for.
"""
import logging
import random
import time
from dataclasses import dataclass

import requests

logger = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_BACKOFF_S = 60.0
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "refusal"}


@dataclass
class Attempt:
    text: str
    finish: str            # stop | length | refusal | <other upstream value>
    cost: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None


class FatalParseError(RuntimeError):
    cost = 0.0


class TransientParseError(RuntimeError):
    cost = 0.0


class _Retryable(Exception):
    def __init__(self, reason: str, retry_after: str | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


def _error_detail(r) -> str:
    """The upstream's own error message, capped at 200 chars. Never r.text:
    a raw body can carry page content or an echoed credential into logs and
    persisted job errors."""
    try:
        err = r.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        return msg[:200] if isinstance(msg, str) else ""
    except Exception:
        return ""


def _auth_header(settings) -> str:
    # Never an f-string on the SecretStr itself: that renders '**********'.
    return f"Bearer {settings.openrouter_api_key.get_secret_value()}"


def _backoff(attempt: int, retry_after: str | None) -> None:
    try:
        delay = float(retry_after) if retry_after else 2 ** attempt + random.random()
    except ValueError:
        delay = 2 ** attempt + random.random()
    time.sleep(min(delay, MAX_BACKOFF_S))


def _call(settings, body: dict, timeout: float) -> Attempt:
    r = requests.post(API, headers={"Authorization": _auth_header(settings)}, json=body, timeout=timeout)
    if r.status_code in RETRYABLE_STATUS:
        raise _Retryable(f"HTTP {r.status_code}", r.headers.get("Retry-After"))
    if r.status_code != 200:
        detail = _error_detail(r)
        raise FatalParseError(f"OpenRouter HTTP {r.status_code}: {detail}" if detail
                              else f"OpenRouter HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as exc:   # requests' JSONDecodeError is a ValueError
        raise _Retryable("HTTP 200 with a non-JSON body") from exc
    usage = data.get("usage") or {}
    # Read the billed cost before the checks below: a response served by the
    # wrong model or provider was still billed.
    billed = float(usage.get("cost") or 0.0)
    served = data.get("model") or ""
    if served != settings.parse_openrouter_model:
        err = FatalParseError(f"OpenRouter served {served!r}, not {settings.parse_openrouter_model!r}")
        err.cost = billed
        raise err
    if (data.get("provider") or "").lower() != "anthropic":
        err = FatalParseError(f"served by provider {data.get('provider')!r}, not Anthropic")
        err.cost = billed
        raise err
    choice = (data.get("choices") or [{}])[0]
    native = choice.get("native_finish_reason")
    finish = FINISH.get(native, native) if native else (choice.get("finish_reason") or "unknown")
    return Attempt(text=(choice.get("message") or {}).get("content") or "", finish=finish, cost=billed,
                   input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                   reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))


def request(settings, body: dict, timeout: float | None = None) -> Attempt:
    """One logical request. Raises TransientParseError or FatalParseError."""
    attempts, last = settings.parse_page_attempts, "no attempt made"
    for attempt in range(1, attempts + 1):
        retry_after = None
        try:
            return _call(settings, body, timeout or settings.parse_page_timeout_s)
        except _Retryable as exc:
            last, retry_after = str(exc), exc.retry_after
        except requests.RequestException as exc:
            last = type(exc).__name__
        if attempt < attempts:   # no backoff after the last attempt
            _backoff(attempt, retry_after)
    raise TransientParseError(f"{last} after {attempts} attempts")
```

`document.py` still imports `parse_page` and `PageError` until Task C8. To keep the tree importable in between, also add this temporary shim at the end of `openrouter.py`. **Task C8 deletes it.**

```python
class PageError(RuntimeError):   # removed in Task C8
    cost = 0.0


def parse_page(settings, page):   # removed in Task C8
    from worker.parsing import policy
    a = request(settings, policy.openrouter_body(settings.parse_openrouter_model, page.pdf))
    return a.text, a.cost
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_openrouter.py tests/test_parse_policy.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/openrouter.py search-service/tests/test_parse_openrouter.py
git commit -m "refactor(parse): openrouter is transport only; fatal vs transient; tokens on every attempt"
```

### Task C3: Quality check (flag-only)

**Files:**
- Create: `search-service/worker/parsing/quality.py`
- Test: `search-service/tests/test_parse_quality.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_quality.py`:

```python
from worker.parsing import quality

LAYER = "Table 2. Emissions 2019 2020 2021: 4.5 3.9 2.1 per cent, 1,250 t"


def test_full_transcription_scores_one():
    assert quality.score(LAYER, LAYER) == 1.0


def test_dropped_numbers_lower_the_score():
    s = quality.score("Table 2. Emissions 2019 2020 2021", LAYER)
    assert s is not None and s < 0.6


def test_comma_and_point_are_the_same_number_and_superscripts_fold():
    assert quality.score("1.250 t ⁴ 1 2 3 9", "1,250 t 4 1 2 3 9") == 1.0


def test_html_markup_numbers_do_not_count():
    out = '<table><tr><td colspan="2">4.5</td><td rowspan="3">3.9</td></tr></table> 2.1 2019 2020'
    assert quality.score(out, "4.5 3.9 2.1 2019 2020") == 1.0


def test_too_few_reference_numbers_is_not_scored():
    assert quality.score("anything", "only 1 2 3 4 numbers") is None


def test_damaged_layer_is_not_scored():
    damaged = "1 2 3 4 5 6 " + "�" * 5
    assert quality.score("1 2 3 4 5 6", damaged) is None
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_quality.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Write `worker/parsing/quality.py`**

```python
"""Numbers kept against the page's own text layer (spec 4.3, flag-only).

Ported from evaluation/parser-eval/score_text_layer.py: the same number regex,
character fold and multiset recall, and the exclusions that apply to a single
output (fewer than MIN_REF_NUMBERS reference numbers; a damaged text layer).
The evaluation's third exclusion, 'suspect' pages, compares several
candidates; there is only one here. That is safe only because the score never
triggers a retry or a failure: it records `quality` and a `low_quality` flag.
Before a retry is ever tied to it, measure the trigger rate on the corpus.
"""
import collections
import re

NUM = re.compile(r"(?<![A-Za-z0-9_.,])[-+−]?\d+(?:[.,]\d+)*")
BAD = re.compile("[�-]")
FOLD = str.maketrans({**{c: str(i) for i, c in enumerate("⁰¹²³⁴⁵⁶⁷⁸⁹")},
                      **{c: str(i) for i, c in enumerate("₀₁₂₃₄₅₆₇₈₉")},
                      **{chr(0xFF10 + i): str(i) for i in range(10)},
                      "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"})
MIN_REF_NUMBERS = 5


def _nums(text: str) -> collections.Counter:
    return collections.Counter(n.replace("−", "-").replace(",", ".").lstrip("+")
                               for n in NUM.findall(text.translate(FOLD)))


def _strip_html(text: str) -> str:
    text = re.sub(r"<(td|th)\b[^>]*>", " | ", text, flags=re.I)
    return re.sub(r"<[^>]+>", " ", text)


def score(output: str, layer: str) -> float | None:
    """Share of the layer's numbers present in the output, or None when the
    page cannot be scored."""
    if len(BAD.findall(layer)) >= 5:
        return None
    ref = _nums(layer)
    total = sum(ref.values())
    if total < MIN_REF_NUMBERS:
        return None
    out = _nums(_strip_html(output))
    return sum(min(v, out[k]) for k, v in ref.items()) / total
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_quality.py -v`
Expected: 6 PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/quality.py search-service/tests/test_parse_quality.py
git commit -m "feat(parse): flag-only numbers-kept quality score per page"
```

### Task C4: The ladder

**Files:**
- Create: `search-service/worker/parsing/ladder.py`
- Test: `search-service/tests/test_parse_ladder.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_ladder.py`:

```python
import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import ladder, openrouter, policy, render
from worker.parsing.openrouter import Attempt
from worker.parsing.pages import SourcePage

LAYER = "layer 1 2 3 4 5"
PAGE = SourcePage(number=7, pdf=b"%PDF-page", layer_chars=900, blank=False)
BIG = SourcePage(number=8, pdf=b"x" * (policy.MAX_PAGE_PDF_BYTES + 1), layer_chars=900, blank=False)


def ok(text="1 2 3 4 5", finish="stop", cost=0.01):
    return Attempt(text=text, finish=finish, cost=cost, input_tokens=10, output_tokens=20, reasoning_tokens=5)


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"))


@pytest.fixture
def api(monkeypatch):
    class API:
        def __init__(self):
            self.replies, self.bodies, self.timeouts = [], [], []

        def __call__(self, settings, body, timeout=None):
            self.bodies.append(body)
            self.timeouts.append(timeout)
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
    a = API()
    monkeypatch.setattr(openrouter, "request", a)
    monkeypatch.setattr(render, "render", lambda pdf, part=None: b"JPEG-" + (part or "page").encode())
    monkeypatch.setattr(render, "text_layer", lambda pdf: LAYER)
    return a


def kinds(api):
    return [b["messages"][0]["content"][0]["type"] for b in api.bodies]


def test_normal_page_is_one_pdf_request(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text, o.attempts) == ("done", "pdf", "1 2 3 4 5", 1)
    assert kinds(api) == ["file"]
    assert o.quality == 1.0 and o.flags == []


def test_refusal_is_retried_once_then_falls_back_to_the_text_layer(settings, api):
    api.replies = [ok("", "refusal"), ok("", "refusal")]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text) == ("fallback", "text_layer", LAYER)
    assert "refusal" in o.error and o.flags == ["fallback"] and o.attempts == 2


def test_refusal_then_success(settings, api):
    api.replies = [ok("", "refusal"), ok()]
    assert ladder.resolve(settings, PAGE).status == "done"


def test_empty_output_on_a_page_with_text_is_retried(settings, api):
    api.replies = [ok(""), ok()]
    assert ladder.resolve(settings, PAGE).text == "1 2 3 4 5"


def test_length_gets_one_bigger_budget_retry_never_an_identical_one(settings, api):
    api.replies = [ok("half", "length"), ok()]
    o = ladder.resolve(settings, PAGE)
    assert o.status == "done" and o.method == "pdf"
    assert [b["max_tokens"] for b in api.bodies] == [policy.MAX_TOKENS, policy.LENGTH_RETRY_MAX_TOKENS]
    assert api.timeouts[1] == policy.LENGTH_RETRY_TIMEOUT_S


def test_length_twice_splits_into_halves(settings, api):
    api.replies = [ok("half", "length"), ok("half", "length"), ok("top 1 2 3"), ok("bottom 4 5")]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text) == ("done", "split", "top 1 2 3\n\nbottom 4 5")
    assert kinds(api) == ["file", "file", "image_url", "image_url"]
    assert "TOP part" in api.bodies[2]["messages"][0]["content"][1]["text"]
    assert "BOTTOM part" in api.bodies[3]["messages"][0]["content"][1]["text"]


def test_length_retry_off_goes_straight_to_the_split(api):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_length_retry=False)
    api.replies = [ok("half", "length"), ok("top"), ok("bottom")]
    assert ladder.resolve(s, PAGE).method == "split"
    assert len(api.bodies) == 3


def test_a_failed_half_falls_back(settings, api):
    api.replies = [ok("half", "length"), ok("half", "length"), ok("top"), ok("b", "length")]
    o = ladder.resolve(settings, PAGE)
    assert o.status == "fallback" and "split" in o.error


def test_oversized_page_goes_as_an_image(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, BIG)
    assert (o.status, o.method) == ("done", "image")
    assert kinds(api) == ["image_url"]


def test_render_failure_falls_back(settings, api, monkeypatch):
    def boom(pdf, part=None):
        raise render.RenderError("too big")
    monkeypatch.setattr(render, "render", boom)
    o = ladder.resolve(settings, BIG)
    assert o.status == "fallback" and "too big" in o.error and api.bodies == []


@pytest.mark.parametrize("exc", [openrouter.FatalParseError("OpenRouter HTTP 402: credits"),
                                 openrouter.TransientParseError("HTTP 503 after 3 attempts")])
def test_fatal_and_transient_are_never_a_fallback(settings, api, exc):
    api.replies = [ok("", "refusal"), exc]
    with pytest.raises(type(exc)) as got:
        ladder.resolve(settings, PAGE)
    assert "page 7" in str(got.value)
    assert got.value.cost == pytest.approx(0.01)


def test_a_batch_result_is_used_without_a_new_request(settings, api):
    o = ladder.resolve(settings, PAGE, first=ok(cost=0.005))
    assert o.status == "done" and api.bodies == [] and o.attempts == 1 and o.cost == 0.005


def test_a_refused_batch_result_gets_one_real_time_retry(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, PAGE, first=ok("", "refusal", cost=0.0))
    assert o.status == "done" and len(api.bodies) == 1


def test_html_table_is_retried_once_and_the_better_reply_kept(settings, api):
    api.replies = [ok("<table><tr><td>1</td></tr></table>"), ok("| a |\n|---|\n| 1 2 3 4 5 |")]
    assert ladder.resolve(settings, PAGE).text.startswith("| a |")
    api.replies = [ok("<table>1</table>"), ok("<table>2</table>")]
    assert ladder.resolve(settings, PAGE).text == "<table>1</table>"


def test_wrapping_fence_is_removed(settings, api):
    api.replies = [ok("```markdown\n# T 1 2 3 4 5\n```")]
    assert ladder.resolve(settings, PAGE).text == "# T 1 2 3 4 5"


def test_low_numbers_kept_is_flagged_not_failed(settings, api):
    api.replies = [ok("no numbers at all")]
    o = ladder.resolve(settings, PAGE)
    assert o.status == "done" and o.flags == ["low_quality"] and o.quality == 0.0


def test_tokens_and_cost_add_up_across_attempts(settings, api):
    api.replies = [ok("", "refusal", cost=0.01), ok(cost=0.02)]
    o = ladder.resolve(settings, PAGE)
    assert o.cost == pytest.approx(0.03)
    assert (o.input_tokens, o.output_tokens, o.reasoning_tokens) == (20, 40, 10)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_ladder.py -v`
Expected: FAIL with `ImportError: cannot import name 'ladder'`.

- [ ] **Step 3: Write `worker/parsing/ladder.py`**

```python
"""One page to a storable outcome (spec 4.1, 4.2).

resolve(settings, page, first=None): `first` is a reply the nightly batch
already paid for; without it the ladder starts with a real-time request.

  1. send the page: as a PDF, or as an image when the single-page PDF is over
     MAX_PAGE_PDF_BYTES
  2. refusal, empty output, or an unknown finish: one more try
  3. finish=length: one retry at LENGTH_RETRY_MAX_TOKENS (if parse_length_retry);
     never an identical retry
  4. still length: the page's top and bottom halves as images, joined
  5. still unsettled: the page's own text layer (status 'fallback')
  A finished page with an HTML table gets one retry; the better reply is kept.

Only page-content problems reach step 5. FatalParseError and
TransientParseError propagate (with the page number and the spend so far): an
outage or an empty credit balance must never be stored as fallback text.
"""
import logging
from dataclasses import dataclass, field

from worker.parsing import openrouter, policy, quality, render
from worker.parsing.openrouter import Attempt, FatalParseError, TransientParseError
from worker.parsing.pages import SourcePage

logger = logging.getLogger(__name__)


@dataclass
class PageOutcome:
    status: str                 # done | fallback
    method: str                 # pdf | image | split | text_layer
    text: str
    finish: str | None
    attempts: int
    cost: float
    error: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    quality: float | None = None
    flags: list = field(default_factory=list)


class _Run:
    def __init__(self, settings, page: SourcePage):
        self.s, self.page = settings, page
        self.attempts, self.cost, self.last_finish = 0, 0.0, None
        self.tokens = [None, None, None]

    def count(self, a: Attempt) -> Attempt:
        self.attempts += 1
        self.cost += a.cost
        self.last_finish = a.finish
        for i, v in enumerate((a.input_tokens, a.output_tokens, a.reasoning_tokens)):
            if v is not None:
                self.tokens[i] = (self.tokens[i] or 0) + v
        return a

    def send(self, kind: str, max_tokens: int = policy.MAX_TOKENS,
             timeout: float | None = None, part: str | None = None) -> Attempt:
        route = self.s.parse_openrouter_model
        if kind == "pdf":
            body = policy.openrouter_body(route, self.page.pdf, max_tokens=max_tokens)
        else:
            body = policy.openrouter_image_body(route, render.render(self.page.pdf, part=part),
                                                part=part, max_tokens=max_tokens)
        try:
            return self.count(openrouter.request(self.s, body, timeout))
        except (FatalParseError, TransientParseError) as exc:
            wrapped = type(exc)(f"page {self.page.number}: {exc}")
            wrapped.cost = self.cost + getattr(exc, "cost", 0.0)
            raise wrapped from exc

    def problem(self, a: Attempt) -> str | None:
        return policy.page_problem(policy.normalize(a.text), a.finish, self.page.layer_chars)

    def _out(self, status, method, text, error, q, flags) -> PageOutcome:
        return PageOutcome(status=status, method=method, text=text, finish=self.last_finish,
                           attempts=self.attempts, cost=self.cost, error=error,
                           input_tokens=self.tokens[0], output_tokens=self.tokens[1],
                           reasoning_tokens=self.tokens[2], quality=q, flags=flags)

    def done(self, text: str, method: str) -> PageOutcome:
        q = quality.score(text, render.text_layer(self.page.pdf))
        flags = ["low_quality"] if q is not None and q < self.s.parse_quality_flag_below else []
        return self._out("done", method, text, None, q, flags)

    def fallback(self, reason: str) -> PageOutcome:
        logger.warning("page %d: using its text layer (%s)", self.page.number, reason)
        return self._out("fallback", "text_layer", render.text_layer(self.page.pdf).strip(),
                         reason, None, ["fallback"])


def resolve(settings, page: SourcePage, first: Attempt | None = None) -> PageOutcome:
    run = _Run(settings, page)
    kind = "image" if len(page.pdf) > policy.MAX_PAGE_PDF_BYTES else "pdf"
    try:
        a = run.count(first) if first is not None else run.send(kind)
        if a.finish != "length" and run.problem(a):
            a = run.send(kind)
        if a.finish == "length" and settings.parse_length_retry:
            a = run.send(kind, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS,
                         timeout=policy.LENGTH_RETRY_TIMEOUT_S)
        if a.finish == "length":
            halves = [run.send("split", part=p) for p in ("top", "bottom")]
            problems = [run.problem(h) for h in halves if run.problem(h)]
            if problems:
                return run.fallback(f"split: {problems[0]}")
            return run.done("\n\n".join(policy.normalize(h.text) for h in halves), "split")
        problem = run.problem(a)
        if problem:
            return run.fallback(problem)
        text = policy.normalize(a.text)
        if policy.has_html_table(text):
            b = run.send(kind)
            if not run.problem(b) and not policy.has_html_table(policy.normalize(b.text)):
                text = policy.normalize(b.text)
            else:
                logger.warning("page %d: HTML table kept after one retry", page.number)
        return run.done(text, kind)
    except render.RenderError as exc:
        return run.fallback(str(exc))
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_ladder.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/ladder.py search-service/tests/test_parse_ladder.py
git commit -m "feat(parse): page ladder — image path, bigger budget, split, text-layer fallback"
```

### Task C5: Streaming split

**Files:**
- Modify: `search-service/worker/parsing/pages.py`
- Test: `search-service/tests/test_parse_pages.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_parse_pages.py`):

```python
def test_iter_pages_yields_one_page_at_a_time():
    import types
    it = pages.iter_pages(_pdf("text", "blank", "drawing"))
    assert isinstance(it, types.GeneratorType)
    first = next(it)
    assert first.number == 1 and not first.blank
    assert [p.number for p in it] == [2, 3]


def test_split_pages_is_iter_pages_as_a_list():
    data = _pdf("text", "drawing")
    assert pages.split_pages(data) == list(pages.iter_pages(data))
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pages.py -v`
Expected: FAIL with `AttributeError: … 'iter_pages'`.

- [ ] **Step 3: Implement.** In `pages.py`, add `from typing import Iterator` and replace `split_pages` with:

```python
def iter_pages(content: bytes) -> Iterator[SourcePage]:
    """Each page as its own PDF, one at a time, so a caller that writes each
    page out (document.py) never holds every page PDF at once."""
    reader = PdfReader(io.BytesIO(content))
    for number, page in enumerate(reader.pages, start=1):
        chars = _layer_chars(page)
        writer = PdfWriter()
        writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        yield SourcePage(number, buf.getvalue(), chars, _is_blank(page, chars))


def split_pages(content: bytes) -> list[SourcePage]:
    """All pages at once: for scripts (batch_parse, the probe), not the worker."""
    return list(iter_pages(content))
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pages.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/pages.py search-service/tests/test_parse_pages.py
git commit -m "feat(parse): iter_pages streams the split one page at a time"
```

### Task C6: Page files

**Files:**
- Create: `search-service/worker/parsing/pagefiles.py`
- Test: `search-service/tests/test_parse_pagefiles.py`
- Possibly modify: `terraform/infrastructure/*.tf` (worker task-role S3 permissions), and a test modelled on `search-service/tests/test_iam_intake_put.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_pagefiles.py`:

```python
import pytest

from app.config import get_settings
from worker.parsing import pagefiles


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCUMENTS_S3_BUCKET", raising=False)
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_key_is_under_the_prefix_by_hash_and_page(local):
    assert pagefiles.key_for("abc", 7) == "derived/parse-pages/abc/p00007.pdf"


def test_local_round_trip_and_delete(local):
    key = pagefiles.key_for("abc", 1)
    pagefiles.put(key, b"%PDF-1")
    assert pagefiles.get(key) == b"%PDF-1"
    pagefiles.delete([key])
    with pytest.raises(FileNotFoundError):
        pagefiles.get(key)


def test_delete_of_a_missing_file_is_quiet(local):
    pagefiles.delete([pagefiles.key_for("nope", 1)])


def test_url_needs_a_bucket(local):
    with pytest.raises(RuntimeError, match="DOCUMENTS_S3_BUCKET"):
        pagefiles.url(pagefiles.key_for("abc", 1))


def test_s3_put_get_url_delete(monkeypatch):
    calls = []

    class FakeS3:
        def put_object(self, **kw):
            calls.append(("put", kw["Bucket"], kw["Key"]))

        def get_object(self, **kw):
            class Body:
                def read(self):
                    return b"%PDF-s3"
            return {"Body": Body()}

        def generate_presigned_url(self, op, Params, ExpiresIn):
            calls.append(("url", op, Params["Key"], ExpiresIn))
            return "https://signed"

        def delete_objects(self, **kw):
            calls.append(("del", len(kw["Delete"]["Objects"])))

    monkeypatch.setenv("DOCUMENTS_S3_BUCKET", "bkt")
    get_settings.cache_clear()
    monkeypatch.setattr(pagefiles, "_s3", lambda: FakeS3())
    key = pagefiles.key_for("h", 2)
    pagefiles.put(key, b"x")
    assert pagefiles.get(key) == b"%PDF-s3"
    assert pagefiles.url(key) == "https://signed"
    pagefiles.delete([key])
    assert calls == [("put", "bkt", key), ("url", "get_object", key, 172800), ("del", 1)]
    get_settings.cache_clear()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pagefiles.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Write `worker/parsing/pagefiles.py`**

```python
"""Single-page files between the split, the nightly batch and recovery.

S3 under parse_pages_s3_prefix when DOCUMENTS_S3_BUCKET is set (deployed, and
MinIO locally); otherwise CACHE_DIR/parse-pages (tests, legacy local). Keyed
by the source file's content hash, so the same bytes never split twice.
Deleted once the document's text is stitched (worker/stages/parse.py).
"""
from pathlib import Path

from app.config import get_settings


def key_for(content_hash: str, page_number: int) -> str:
    return f"{get_settings().parse_pages_s3_prefix}{content_hash}/p{page_number:05d}.pdf"


def _local(key: str) -> Path:
    return Path(get_settings().cache_dir) / "parse-pages" / key


def _s3():
    import boto3
    return boto3.client("s3")


def put(key: str, data: bytes) -> None:
    bucket = get_settings().documents_s3_bucket
    if bucket:
        _s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/pdf")
        return
    path = _local(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def get(key: str) -> bytes:
    bucket = get_settings().documents_s3_bucket
    if bucket:
        return _s3().get_object(Bucket=bucket, Key=key)["Body"].read()
    return _local(key).read_bytes()


def url(key: str) -> str:
    """Presigned GET link for a batch item (fetched when the batch runs)."""
    s = get_settings()
    if not s.documents_s3_bucket:
        raise RuntimeError("batch file URLs need DOCUMENTS_S3_BUCKET")
    return _s3().generate_presigned_url("get_object", Params={"Bucket": s.documents_s3_bucket, "Key": key},
                                        ExpiresIn=s.parse_page_url_ttl_s)


def delete(keys: list[str]) -> None:
    if not keys:
        return
    bucket = get_settings().documents_s3_bucket
    if bucket:
        s3 = _s3()
        for i in range(0, len(keys), 1000):   # DeleteObjects takes at most 1000 keys
            s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                     "Quiet": True})
        return
    for key in keys:
        _local(key).unlink(missing_ok=True)
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_pagefiles.py -v`
Expected: 5 PASS.

- [ ] **Step 5: IAM check.** The worker needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on `derived/parse-pages/*`.
Run: `grep -n "s3:PutObject\|s3:DeleteObject\|s3:GetObject\|intake/\|documents/" terraform/infrastructure/iam.tf terraform/infrastructure/ecs.tf`. If that path doesn't exist, grep `terraform/infrastructure/` for `PutObject`.
If the worker task role's statements name specific prefixes that don't cover `derived/parse-pages/*`, add that prefix to the same statements. Add a test modelled on `tests/test_iam_intake_put.py` that asserts the worker policy grants the three actions on the new prefix. If the policy already grants the whole bucket, record that in the commit message and add no test.

- [ ] **Step 6: Commit**

```bash
git add search-service/worker/parsing/pagefiles.py search-service/tests/test_parse_pagefiles.py terraform/ search-service/tests/
git commit -m "feat(parse): single-page file store (S3 derived prefix or local dir)"
```

### Task C7: Page store

**Files:**
- Create: `search-service/worker/parsing/store.py`
- Test: `search-service/tests/test_parse_store_db.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_store_db.py`. Start the file with the imports, guard, constants, `db` fixture and `_doc` helper from `tests/test_parse_pages_schema_db.py` (Task A3), with `_TEST_DB = "askwri_parse_store_test"`. Then:

```python
from worker.parsing import store
from worker.parsing.ladder import PageOutcome


def _split(conn, d, n=3, oversized=()):
    store.insert_split(conn, d, "h", [store.NewPage(i, f"k{i}", 100 * i, i in oversized)
                                      for i in range(1, n + 1)])


def test_insert_and_load_in_page_order(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 3, oversized={2})
        rows = store.load(conn, d, "h")
    assert [r.page_number for r in rows] == [1, 2, 3]
    assert [r.status for r in rows] == ["pending"] * 3
    assert [r.oversized for r in rows] == [False, True, False]
    assert rows[2].layer_chars == 300 and rows[0].s3_key == "k1"


def test_insert_split_is_idempotent_and_keeps_finished_pages(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 2)
        r1 = store.load(conn, d, "h")[0]
        store.save(conn, r1.id, PageOutcome("done", "pdf", "t", "stop", 1, 0.01))
        _split(conn, d, 2)
        rows = store.load(conn, d, "h")
    assert len(rows) == 2 and rows[0].status == "done" and rows[0].text == "t"


def test_save_writes_every_field(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 1)
        r = store.load(conn, d, "h")[0]
        store.save(conn, r.id, PageOutcome("fallback", "text_layer", "layer", "refusal", 2, 0.03,
                                           error="refusal", input_tokens=1, output_tokens=2,
                                           reasoning_tokens=3, quality=None, flags=["fallback"]))
        row = conn.execute("SELECT status, method, text, finish, attempts, cost, error, input_tokens, "
                           "output_tokens, reasoning_tokens, quality, flags FROM parse_pages WHERE id=%s",
                           (r.id,)).fetchone()
    assert row[:5] == ("fallback", "text_layer", "layer", "refusal", 2)
    assert float(row[5]) == pytest.approx(0.03) and row[6] == "refusal"
    assert row[7:] == (1, 2, 3, None, ["fallback"])


def test_save_replaces_attempts_and_cost(db):
    """A batch-returned row already carries one attempt and its apportioned
    cost; the ladder's outcome includes them, so save replaces, not adds."""
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 1)
        r = store.load(conn, d, "h")[0]
        conn.execute("UPDATE parse_pages SET status='returned', attempts=1, cost=0.005 WHERE id=%s", (r.id,))
        store.save(conn, r.id, PageOutcome("done", "pdf", "t", "stop", 2, 0.015))
        attempts, cost = conn.execute("SELECT attempts, cost FROM parse_pages WHERE id=%s", (r.id,)).fetchone()
    assert attempts == 2 and float(cost) == pytest.approx(0.015)


def test_other_hashes_are_not_loaded_and_delete_clears_a_document(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 2)
        store.insert_split(conn, d, "other", [store.NewPage(1, "x", 0, False)])
        assert len(store.load(conn, d, "h")) == 2
        assert store.delete_for_documents(conn, [d]) == 3
        assert store.load(conn, d, "h") == []
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_store_db.py -v`
Expected: FAIL with `ImportError: cannot import name 'store'`.

- [ ] **Step 3: Write `worker/parsing/store.py`**

```python
"""parse_pages reads and writes. Every function takes an open connection and
runs short statements; callers never hold it across a model call."""
from dataclasses import dataclass

from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class NewPage:
    page_number: int
    s3_key: str
    layer_chars: int
    oversized: bool


@dataclass
class PageRow:
    id: object
    page_number: int
    status: str
    s3_key: str
    layer_chars: int
    oversized: bool
    text: str | None
    method: str | None
    finish: str | None
    attempts: int
    cost: float | None
    input_tokens: int | None
    output_tokens: int | None
    flags: list


_COLS = ("id, page_number, status, s3_key, layer_chars, oversized, text, method, finish, "
         "attempts, cost, input_tokens, output_tokens, flags")


def load(conn, document_id, content_hash: str) -> list[PageRow]:
    rows = conn.execute(
        f"SELECT {_COLS} FROM parse_pages WHERE document_id=%s AND content_hash=%s ORDER BY page_number",
        (document_id, content_hash)).fetchall()
    return [PageRow(*r[:10], float(r[10]) if r[10] is not None else None, r[11], r[12], list(r[13] or []))
            for r in rows]


def insert_split(conn, document_id, content_hash: str, pages: list[NewPage]) -> None:
    """One row per non-blank page, in one transaction; existing rows are kept."""
    with conn.transaction():
        for p in pages:
            conn.execute(
                """INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key, layer_chars, oversized)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (document_id, content_hash, page_number) DO NOTHING""",
                (document_id, content_hash, p.page_number, p.s3_key, p.layer_chars, p.oversized))


def save(conn, row_id, outcome) -> None:
    """Store a ladder outcome. Its attempts and cost already include any batch
    attempt it started from (document._first), so they replace the row's."""
    conn.execute(
        """UPDATE parse_pages SET status=%s, method=%s, text=%s, finish=%s, attempts=%s, cost=%s,
                  error=%s, input_tokens=%s, output_tokens=%s, reasoning_tokens=%s, quality=%s,
                  flags=%s, updated_at=now()
           WHERE id=%s""",
        (outcome.status, outcome.method, outcome.text, outcome.finish, outcome.attempts, outcome.cost,
         outcome.error, outcome.input_tokens, outcome.output_tokens, outcome.reasoning_tokens,
         outcome.quality, Jsonb(outcome.flags), row_id))


def delete_for_documents(conn, document_ids: list) -> int:
    return conn.execute("DELETE FROM parse_pages WHERE document_id = ANY(%s)", (document_ids,)).rowcount
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_store_db.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/store.py search-service/tests/test_parse_store_db.py
git commit -m "feat(parse): parse_pages store"
```

### Task C8: Document orchestrator

**Files:**
- Modify: `search-service/worker/parsing/document.py` (rewrite; keep `check_parse_config` verbatim)
- Modify: `search-service/worker/parsing/openrouter.py` (delete the C2 shim)
- Test: `search-service/tests/test_parse_document.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_document.py`. They are hermetic: the store, page files and ladder are in-memory fakes.

```python
import contextlib
import logging
import uuid

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, ladder, openrouter, pagefiles, pages, store
from worker.parsing.ladder import PageOutcome
from worker.parsing.pages import SourcePage

DOC = {"id": uuid.uuid4(), "content_hash": "h"}


def _settings(**kw):
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), **kw)


class FakeStore:
    def __init__(self):
        self.rows = {}

    def load(self, conn, document_id, content_hash):
        return sorted(self.rows.values(), key=lambda r: r.page_number)

    def insert_split(self, conn, document_id, content_hash, new):
        have = {r.page_number for r in self.rows.values()}
        for p in new:
            if p.page_number not in have:
                rid = uuid.uuid4()
                self.rows[rid] = store.PageRow(rid, p.page_number, "pending", p.s3_key, p.layer_chars,
                                               p.oversized, None, None, None, 0, None, None, None, [])

    def save(self, conn, row_id, o):
        r = self.rows[row_id]
        r.status, r.method, r.text, r.finish, r.flags = o.status, o.method, o.text, o.finish, o.flags

    def set(self, page_number, **kw):
        r = next(r for r in self.rows.values() if r.page_number == page_number)
        for k, v in kw.items():
            setattr(r, k, v)


@pytest.fixture
def env(monkeypatch):
    fs, files, seen = FakeStore(), {}, []
    monkeypatch.setattr(document, "get_settings", lambda: _settings(parse_batch_enabled=True))
    monkeypatch.setattr(document, "_conn", lambda: contextlib.nullcontext(None))
    for name in ("load", "insert_split", "save"):
        monkeypatch.setattr(store, name, getattr(fs, name))
    monkeypatch.setattr(pagefiles, "put", lambda k, d: files.__setitem__(k, d))
    monkeypatch.setattr(pagefiles, "get", lambda k: files[k])
    monkeypatch.setattr(pages, "iter_pages", lambda c: iter([
        SourcePage(1, b"p1", 900, False), SourcePage(2, b"p2", 0, True), SourcePage(3, b"p3", 900, False)]))

    def resolve(settings, page, first=None):
        seen.append((page.number, first))
        return PageOutcome("done", "pdf", f"text {page.number}", "stop", 1, 0.01)
    monkeypatch.setattr(ladder, "resolve", resolve)
    return fs, files, seen


def run(mode="immediate", loader=lambda: b"%PDF-"):
    return document.parse_with_pages(DOC, mode, loader)


def test_immediate_splits_skips_blanks_parses_and_stitches(env):
    fs, files, seen = env
    got = run()
    assert sorted(n for n, _ in seen) == [1, 3]
    assert got.full_text == "text 1\n\ntext 3"
    assert [b["page"] for b in got.boundaries] == [1, 3]
    assert got.notes == {}


def test_nightly_with_batch_on_defers_after_splitting(env):
    fs, files, seen = env
    assert run("nightly") == document.DEFERRED
    assert len(fs.rows) == 2 and seen == [] and len(files) == 2


def test_nightly_with_batch_off_parses_now(env, monkeypatch):
    monkeypatch.setattr(document, "get_settings", lambda: _settings())
    assert run("nightly").full_text == "text 1\n\ntext 3"


def test_a_submitted_page_defers_even_in_immediate_mode(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="submitted")
    assert run("immediate") == document.DEFERRED and seen == []


def test_only_oversized_pending_pages_do_not_defer(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="done", text="t1", method="pdf")
    fs.set(3, oversized=True)
    got = run("nightly")
    assert [n for n, _ in seen] == [3] and got.full_text == "t1\n\ntext 3"


def test_returned_rows_pass_their_batch_reply_to_the_ladder(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="returned", text="batch text", finish="stop", attempts=1, cost=0.004)
    fs.set(3, status="returned", text=None, finish=None, attempts=2)
    run("nightly")
    firsts = dict(seen)
    assert firsts[1].text == "batch text" and firsts[1].cost == 0.004
    assert firsts[3] is None


def test_finished_rows_are_not_parsed_again_and_the_file_is_not_reloaded(env):
    fs, files, seen = env
    run()
    seen.clear()
    assert run(loader=lambda: pytest.fail("must not download")).full_text == "text 1\n\ntext 3"
    assert seen == []


def test_no_file_returns_none(env):
    assert run(loader=lambda: None) is None


def test_notes_list_image_split_fallback_and_low_quality_pages(env, monkeypatch):
    outs = {1: PageOutcome("done", "split", "a", "stop", 3, 0.0, flags=["low_quality"]),
            3: PageOutcome("fallback", "text_layer", "b", "refusal", 2, 0.0, flags=["fallback"])}
    monkeypatch.setattr(ladder, "resolve", lambda st, p, first=None: outs[p.number])
    assert run().notes == {"split": [1], "low_quality": [1], "fallback": [3]}


def test_a_fatal_page_keeps_the_finished_ones_and_raises(env, monkeypatch, caplog):
    fs, files, seen = env
    # One worker thread: pages run in order, so page 1 finishes before page 3 fails.
    monkeypatch.setattr(document, "get_settings", lambda: _settings(parse_concurrency=1))

    def resolve(settings, page, first=None):
        if page.number == 3:
            e = openrouter.FatalParseError("page 3: OpenRouter HTTP 402: credits")
            e.cost = 0.02
            raise e
        return PageOutcome("done", "pdf", "one", "stop", 1, 0.01)
    monkeypatch.setattr(ladder, "resolve", resolve)
    with caplog.at_level(logging.INFO, logger="worker.parsing.document"):
        with pytest.raises(openrouter.FatalParseError, match="402"):
            run()
    assert {r.page_number: r.status for r in fs.rows.values()} == {1: "done", 3: "pending"}
    assert "billed $0.0300" in caplog.text


def test_page_keys_are_returned_for_cleanup(env):
    fs, files, seen = env
    assert sorted(run().page_keys) == sorted(files)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_document.py -v`
Expected: FAIL with `AttributeError: module 'worker.parsing.document' has no attribute 'parse_with_pages'`.

- [ ] **Step 3: Rewrite `worker/parsing/document.py`.** Keep `check_parse_config` exactly as it is now (copy it across verbatim). Everything else becomes:

```python
"""A whole document under the parse policy: page by page, resumable.

parse_with_pages(doc, mode, load_bytes) -> ParsedText | DEFERRED | None
  1. Load this source file's rows from parse_pages. None yet: split the PDF
     (streaming), store each non-blank page's file, insert the rows in one
     transaction. load_bytes() is called only then; None means no file.
  2. Any page 'submitted': DEFERRED. A page a batch may still return is never
     sent again.
     Nightly mode with the batch on and any non-oversized page 'pending':
     DEFERRED; the midnight batch takes it. Oversized pages never go in a batch.
  3. Every 'pending' or 'returned' page through the ladder, page-parallel. Each
     outcome is written as it arrives, so a failure keeps every finished page.
  4. Stitch the done/fallback pages; notes name the pages that took the image,
     split or fallback path or were flagged low_quality.
No pooled connection is held while a model call is in flight.
"""
import hashlib
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from app.config import get_settings
from app.db import get_pool
from worker.parsing import ladder, pagefiles, pages, policy, store
from worker.parsing.openrouter import Attempt

logger = logging.getLogger(__name__)

DEFERRED = "deferred"
FINISHED = ("done", "fallback")


@dataclass
class ParsedText:
    full_text: str
    boundaries: list
    notes: dict
    page_keys: list = field(default_factory=list)


# check_parse_config(settings): unchanged, copied verbatim from the old module.


def _conn():
    return get_pool().connection()


def _split(document_id, content_hash: str, content: bytes) -> list:
    new = []
    for p in pages.iter_pages(content):
        if p.blank:
            continue
        key = pagefiles.key_for(content_hash, p.number)
        pagefiles.put(key, p.pdf)
        new.append(store.NewPage(p.number, key, p.layer_chars, len(p.pdf) > policy.MAX_PAGE_PDF_BYTES))
    with _conn() as conn:
        store.insert_split(conn, document_id, content_hash, new)
        return store.load(conn, document_id, content_hash)


def _first(row) -> Attempt | None:
    """The batch's reply for a 'returned' row, or None (start fresh)."""
    if row.status != "returned" or not row.finish:
        return None
    return Attempt(text=row.text or "", finish=row.finish, cost=float(row.cost or 0.0),
                   input_tokens=row.input_tokens, output_tokens=row.output_tokens)


def _run(settings, rows: list) -> None:
    stop = threading.Event()
    spent, failure = 0.0, None

    def task(row):
        if stop.is_set():
            return row, None
        page = pages.SourcePage(row.page_number, pagefiles.get(row.s3_key), row.layer_chars, False)
        return row, ladder.resolve(settings, page, _first(row))

    with ThreadPoolExecutor(max_workers=settings.parse_concurrency) as pool:
        futures = [pool.submit(task, r) for r in rows]
        for f in as_completed(futures):
            if f.cancelled():
                continue
            try:
                row, outcome = f.result()
            except Exception as exc:  # noqa: BLE001: stop the document; keep what finished
                spent += getattr(exc, "cost", 0.0)
                if failure is None:
                    failure = exc
                    stop.set()
                    for g in futures:
                        g.cancel()
                continue
            if outcome is None:
                continue
            spent += outcome.cost
            with _conn() as conn:
                store.save(conn, row.id, outcome)
    if failure is not None:
        logger.info("sonnet parse failed: %d pages to do, billed $%.4f for the pages that returned",
                    len(rows), spent)
        raise failure
    logger.info("sonnet parse: %d pages sent, billed $%.4f", len(rows), spent)


def assemble(rows: list) -> ParsedText:
    unfinished = [r.page_number for r in rows if r.status not in FINISHED]
    if unfinished:
        raise RuntimeError(f"pages left unfinished: {unfinished[:10]}")
    full, bounds = pages.stitch({r.page_number: r.text or "" for r in rows})
    notes: dict[str, list] = {}
    for r in rows:
        if r.method in ("image", "split"):
            notes.setdefault(r.method, []).append(r.page_number)
        if "low_quality" in r.flags:
            notes.setdefault("low_quality", []).append(r.page_number)
        if r.status == "fallback":
            notes.setdefault("fallback", []).append(r.page_number)
    return ParsedText(full, bounds, notes, [r.s3_key for r in rows])


def parse_with_pages(doc: dict, mode: str, load_bytes):
    settings = get_settings()
    content, content_hash = None, doc.get("content_hash")
    if not content_hash:
        content = load_bytes()
        if content is None:
            return None
        content_hash = hashlib.sha256(content).hexdigest()
    with _conn() as conn:
        rows = store.load(conn, doc["id"], content_hash)
    if not rows:
        if content is None:
            content = load_bytes()
            if content is None:
                return None
        rows = _split(doc["id"], content_hash, content)
        content = None   # the whole file is not needed past the split
    if any(r.status == "submitted" for r in rows):
        return DEFERRED
    nightly = mode == "nightly" and settings.parse_batch_enabled
    if nightly and any(r.status == "pending" and not r.oversized for r in rows):
        return DEFERRED
    todo = [r for r in rows if r.status in ("pending", "returned")]
    if todo:
        _run(settings, todo)
        with _conn() as conn:
            rows = store.load(conn, doc["id"], content_hash)
    return assemble(rows)
```

- [ ] **Step 4: Delete the Task C2 shim** (`PageError` and `parse_page`) from `openrouter.py`, and move its one other caller to the ladder. In `evaluation/parser-eval/run_adapter.py`, the openrouter branch of `one()` becomes:

```python
        if a.transport == "openrouter":
            outcome = ladder.resolve(settings, page)
            row.update(cost=outcome.cost, method=outcome.method, input_tokens=outcome.input_tokens,
                       output_tokens=outcome.output_tokens, reasoning_tokens=outcome.reasoning_tokens)
            if outcome.status != "done":
                raise RuntimeError(f"page {page.number}: {outcome.error}")
            text = outcome.text
```

  and its import line becomes `from worker.parsing import ladder, policy  # noqa: E402`. A fallback page counts as an error row in the gate, as a refusal did before. This is the real-time path the worker runs, ladder included.

Run: `grep -rn "parse_page\b\|PageError\|parse_document\b" search-service evaluation --include=*.py`
Expected: hits only in `tests/test_parse_backend.py` (fixed in Task C9) and `worker/stages/parse.py` (rewritten in Task C9). The old `test_parse_openrouter.py` was replaced in C2.

- [ ] **Step 5: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_document.py tests/test_parse_openrouter.py tests/test_parse_ladder.py tests/test_batch_parse_script.py -v`
Expected: all PASS. Between this commit and Task C9's, `test_parse_backend.py::test_sonnet_branch_dispatches_to_the_policy_parser` fails, because the stage still calls the removed `parse_document`. Task C9 is the next task and fixes both; do not push between them.

- [ ] **Step 6: Commit**

```bash
git add search-service/worker/parsing/ search-service/tests/test_parse_document.py evaluation/parser-eval/run_adapter.py
git commit -m "feat(parse): page-by-page document parse; resumable; can defer to the batch"
```

### Task C9: Parse stage integration

**Files:**
- Modify: `search-service/worker/stages/parse.py`
- Modify: `search-service/worker/queue.py` (add `parse_mode_for`)
- Modify: `search-service/tests/test_worker_stages.py`
- Possibly modify: `search-service/tests/test_parse_backend.py`, `search-service/tests/test_worker_pipeline.py` (Step 6)

- [ ] **Step 1: Write the failing tests.** In `tests/test_worker_stages.py`, inside the parse-cache test class (the one defining `_seed` and `_forbid_parse`, around line 770):

  1. In `_forbid_parse`, add a third sentinel so a cache hit must not reach the sonnet path:

```python
        monkeypatch.setattr("worker.stages.parse._parse_sonnet", boom)
```

  2. In `test_pypdf_text_is_not_reused_under_sonnet` and `test_cleared_stamp_reparses`, replace the line `monkeypatch.setattr("worker.stages.parse._parse_pdf", lambda c: ("sonnet text", [{"page": 1, "end_pos": 11}]))` with:

```python
        from worker.parsing.document import ParsedText
        monkeypatch.setattr("worker.stages.parse._parse_sonnet",
                            lambda doc, mode: ParsedText("sonnet text", [{"page": 1, "end_pos": 11}], {}))
```

  3. Add to the same class:

```python
    def test_deferred_parse_writes_nothing_and_leaves_status(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "old text", "mistral", "m", parsed_hash=None)
        monkeypatch.setattr("worker.stages.parse._parse_sonnet", lambda doc, mode: "deferred")
        from worker.stages.parse import run
        assert run(doc_id) == "deferred"
        with psycopg.connect(stages_test_db) as conn:
            text, = conn.execute("SELECT full_text FROM document_texts WHERE document_id=%s", (doc_id,)).fetchone()
            status, = conn.execute("SELECT status FROM documents WHERE id=%s", (doc_id,)).fetchone()
        assert text == "old text" and status == "draft"

    def test_parse_notes_written_fresh_and_kept_on_a_cache_hit(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "old", "mistral", "m", parsed_hash=None)
        from worker.parsing.document import ParsedText
        monkeypatch.setattr("worker.stages.parse._parse_sonnet",
                            lambda doc, mode: ParsedText("new text", [{"page": 1, "end_pos": 8}], {"fallback": [1]}))
        from worker.stages.parse import run
        run(doc_id)
        with psycopg.connect(stages_test_db) as conn:
            conn.execute("UPDATE document_texts SET parsed_content_hash='abc123' WHERE document_id=%s", (doc_id,))
            conn.execute("UPDATE documents SET content_hash='abc123' WHERE id=%s", (doc_id,))
        self._forbid_parse(monkeypatch)
        run(doc_id)
        with psycopg.connect(stages_test_db) as conn:
            notes, = conn.execute("SELECT parse_notes FROM document_texts WHERE document_id=%s", (doc_id,)).fetchone()
        assert notes == {"fallback": [1]}

    def test_sonnet_path_gets_the_running_jobs_parse_mode(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "old", "mistral", "m", parsed_hash=None)
        with psycopg.connect(stages_test_db) as conn:
            conn.execute("INSERT INTO ingestion_jobs (document_id, status, parse_mode) VALUES (%s,'running','nightly')",
                         (doc_id,))
        modes = []
        monkeypatch.setattr("worker.stages.parse._parse_sonnet",
                            lambda doc, mode: (modes.append(mode), "deferred")[1])
        from worker.stages.parse import run
        run(doc_id)
        assert modes == ["nightly"]

    def test_no_running_job_means_immediate(self, tmp_path, stages_test_db, monkeypatch):
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "old", "mistral", "m", parsed_hash=None)
        modes = []
        monkeypatch.setattr("worker.stages.parse._parse_sonnet",
                            lambda doc, mode: (modes.append(mode), "deferred")[1])
        from worker.stages.parse import run
        run(doc_id)
        assert modes == ["immediate"]

    def test_sonnet_end_to_end_with_a_fake_model(self, tmp_path, stages_test_db, monkeypatch):
        """The fixture PDF through split -> page store -> ladder -> stitch, the
        model faked at the transport. Page files are deleted afterwards."""
        doc_id = self._seed(tmp_path, monkeypatch, stages_test_db, "old", "mistral", "m", parsed_hash=None)
        monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
        from app.config import get_settings
        get_settings.cache_clear()
        from worker.parsing import openrouter
        from worker.parsing.openrouter import Attempt
        monkeypatch.setattr(openrouter, "request", lambda s, body, timeout=None: Attempt("page text", "stop", 0.01))
        from worker.stages.parse import run
        assert run(doc_id) is None
        with psycopg.connect(stages_test_db) as conn:
            text, backend = conn.execute("SELECT full_text, parse_backend FROM document_texts WHERE document_id=%s",
                                         (doc_id,)).fetchone()
            n_done, = conn.execute("SELECT count(*) FROM parse_pages WHERE document_id=%s AND status='done'",
                                   (doc_id,)).fetchone()
        assert text.startswith("page text") and n_done >= 1
        assert not list((tmp_path / "cache" / "parse-pages").rglob("*.pdf"))
```

  Read `_insert_document` (around line 502) before running. If it leaves `content_hash` NULL, `parse_with_pages` hashes the bytes itself and no stamp is written. In that case drop the `backend == "sonnet"` expectation in the last test, as shown above; don't change the helper.

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_stages.py -v -k "Cache or cache or deferred or parse_mode or end_to_end or notes"`
Expected: the new tests FAIL (`AttributeError: … '_parse_sonnet'`).

- [ ] **Step 3: Add `parse_mode_for` to `worker/queue.py`**

```python
def parse_mode_for(conn, document_id) -> str:
    """The running job's parse_mode; 'immediate' when no job is running (a
    stage invoked directly, as tests and scripts do)."""
    row = conn.execute(
        """SELECT parse_mode FROM ingestion_jobs WHERE document_id = %s AND status = 'running'
           ORDER BY created_at DESC LIMIT 1""", (document_id,)).fetchone()
    return row[0] if row else "immediate"
```

- [ ] **Step 4: Change `worker/stages/parse.py`**

  1. Replace `_parse_pdf` (which dispatched on the backend) with a pypdf-only function, and add `_parse_sonnet`:

```python
def _parse_pdf(content: bytes) -> tuple[str, list]:
    """The text-layer parser (PARSE_BACKEND=pypdf). The sonnet backend goes
    through _parse_sonnet, page by page."""
    return _parse_pdf_pypdf(content)


def _parse_sonnet(doc, mode: str):
    """ParsedText, document.DEFERRED, or None when there is no file."""
    from worker.parsing import document
    return document.parse_with_pages(doc, mode, lambda: _load_pdf_bytes(doc))
```

  2. In `run()`, replace everything from the first line of the body (`with get_pool().connection() as conn:`) through `full_text, boundaries = f"{doc['title']}\n\n{summary}", []` with:

```python
    from worker.queue import parse_mode_for   # here: worker.queue imports worker.stages
    settings = get_settings()
    with get_pool().connection() as conn:
        doc = fetch_document(conn, document_id)
        cached = _cached_parse(conn, doc)
        mode = parse_mode_for(conn, document_id)
    # The sonnet parse makes many model calls: no connection is held across it.
    parsed = None
    if cached is None and settings.parse_backend == "sonnet":
        parsed = _parse_sonnet(doc, mode)
        if parsed == "deferred":
            logger.info(f"{doc['external_id']}: parse deferred to the nightly batch")
            return "deferred"
    with get_pool().connection() as conn:
        content = None
        kept_backend = kept_model = None
        notes = None
        if cached is not None:
            # Unchanged bytes: re-use the stored text and skip the download AND
            # the parse call. Everything downstream still runs (metadata
            # extraction below, then summarize/classify/embed).
            full_text, boundaries, kept_backend, kept_model = cached
            logger.info(f"{doc['external_id']}: parse cache hit ({kept_backend}), re-using stored text")
            from_pdf = True
        elif parsed is not None:
            full_text, boundaries, notes = parsed.full_text, parsed.boundaries, parsed.notes
            from_pdf = True
        else:
            content = _load_pdf_bytes(doc)
            from_pdf = content is not None
            if content is not None:
                full_text, boundaries = _parse_pdf(content)
            else:
                src = doc["source_metadata"] or {}
                summary = (src.get("metadata") or {}).get("summary") or src.get("summary") or ""
                if not summary:
                    logger.warning(f"{doc['external_id']}: no file and no summary -> needs_review")
                    conn.execute("UPDATE documents SET status='needs_review', updated_at=now() WHERE id=%s AND status <> 'withdrawn'",
                                 (document_id,))
                    return "needs_review"
                full_text, boundaries = f"{doc['title']}\n\n{summary}", []
```

  Everything after that block stays as it is, indented inside the second `with`. The sonnet-with-no-file case falls through to the `else` branch. `_load_pdf_bytes` returns None again and the summary fallback runs, as today.

  3. Replace the `document_texts` upsert so it also writes `parse_notes`: overwritten on a fresh parse, kept on a cache hit:

```python
        conn.execute(
            """INSERT INTO document_texts
                   (document_id, full_text, page_boundaries, char_count,
                    parsed_content_hash, parse_backend, parse_model, parse_notes)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (document_id) DO UPDATE
               SET full_text = EXCLUDED.full_text, page_boundaries = EXCLUDED.page_boundaries,
                   char_count = EXCLUDED.char_count,
                   parsed_content_hash = EXCLUDED.parsed_content_hash,
                   parse_backend = EXCLUDED.parse_backend, parse_model = EXCLUDED.parse_model,
                   parse_notes = CASE WHEN %s THEN document_texts.parse_notes
                                      ELSE EXCLUDED.parse_notes END""",
            (document_id, full_text, Jsonb(boundaries), len(full_text),
             stamp_hash,
             stamp_backend if stamp_hash else None,
             stamp_model if stamp_hash else None,
             Jsonb(notes) if notes else None,
             kept_backend is not None),
        )
```

  4. The function ends with `return None` inside the `with`. Dedent it to function level and put the page-file cleanup before it, so the cleanup runs only after the text has committed:

```python
    if parsed is not None:
        try:
            from worker.parsing import pagefiles
            pagefiles.delete(parsed.page_keys)
        except Exception:  # noqa: BLE001: leftover page files cost storage, not correctness
            logger.warning(f"{doc['external_id']}: page file cleanup failed", exc_info=True)
    return None
```

  Also remove the second `settings = get_settings()` near the stamp code, which the new first line makes redundant.

- [ ] **Step 5: Run the parse-stage tests**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_stages.py -v`
Expected: all PASS.

- [ ] **Step 6: Run the whole Python suite** (DB tests on: `export REQUIRE_DB_TESTS=1` first)

Run: `cd search-service && ./venv/bin/python -m pytest tests/ -q`
Expected: no failures, after one known test change. `tests/test_parse_backend.py::test_sonnet_branch_dispatches_to_the_policy_parser` patches the removed `document.parse_document` and expects `_parse_pdf` to dispatch. Dispatch now happens in `run()`, which Step 1's `test_sonnet_path_gets_the_running_jobs_parse_mode` covers. Replace that test with:

```python
def test_sonnet_goes_through_the_page_pipeline(monkeypatch):
    from worker.parsing import document
    from worker.stages import parse
    seen = []
    monkeypatch.setattr(document, "parse_with_pages",
                        lambda doc, mode, load: seen.append((doc["id"], mode)) or "deferred")
    assert parse._parse_sonnet({"id": "d1"}, "nightly") == "deferred"
    assert seen == [("d1", "nightly")]
```

If `test_worker_pipeline.py` (around line 557) patches `_parse_pdf` while `PARSE_BACKEND=sonnet`, patch `_parse_sonnet` with an equivalent `lambda doc, mode: ParsedText(...)` instead. Leave it unchanged under pypdf. Never change production code to satisfy an old dispatch assumption.

- [ ] **Step 7: Commit**

```bash
git add search-service/worker/stages/parse.py search-service/worker/queue.py search-service/tests/
git commit -m "feat(parse): stage uses the page pipeline, can defer, records parse_notes"
```

### Task C10: `reingest_all --immediate`, and `--reparse` clears the page store

**Files:**
- Modify: `search-service/scripts/reingest_all.py`
- Modify: `search-service/worker/queue.py` (`enqueue` gains `parse_mode`)
- Test: `search-service/tests/test_reingest_all_script.py`, `search-service/tests/test_worker_queue.py`

- [ ] **Step 1: Write the failing tests.** Append to `tests/test_reingest_all_script.py`:

```python
def test_immediate_flag_parses_and_requires_ids():
    import pytest
    from scripts import reingest_all as r
    assert r._parse_args(["--ids", "a,b", "--immediate"]).immediate is True
    with pytest.raises(SystemExit):
        r.main(["--immediate"])


def test_reparse_clears_the_page_store_and_immediate_reaches_enqueue(monkeypatch):
    import contextlib
    from scripts import reingest_all as r
    executed, enqueued = [], []

    class Conn:
        def execute(self, sql, params=None):
            executed.append(sql)

            class Result:
                def fetchall(self):
                    return [("d1",)]
            return Result()

    class Pool:
        def connection(self):
            return contextlib.nullcontext(Conn())

    monkeypatch.setattr(r, "get_pool", lambda: Pool())
    monkeypatch.setattr(r, "enqueue", lambda conn, doc_id, parse_mode="nightly": enqueued.append((doc_id, parse_mode)))
    assert r.reingest_all(["d1"], reparse=True, immediate=True) == 1
    assert any("DELETE FROM parse_pages" in s for s in executed)
    assert enqueued == [("d1", "immediate")]
```

Add to `class TestWorkerQueue` in `tests/test_worker_queue.py` (module fixtures `worker_test_db`, `clean_db`, helper `_insert_document`):

```python
    def test_enqueue_sets_parse_mode_and_immediate_switches_an_open_job(self, worker_test_db):
        from worker import queue
        with psycopg.connect(worker_test_db) as conn:
            d = _insert_document(conn)
            j = queue.enqueue(conn, d)
            assert conn.execute("SELECT parse_mode FROM ingestion_jobs WHERE id=%s", (j,)).fetchone()[0] == "nightly"
            conn.execute("UPDATE ingestion_jobs SET awaiting_batch=true WHERE id=%s", (j,))
            assert queue.enqueue(conn, d, parse_mode="immediate") == j
            row = conn.execute("SELECT parse_mode, awaiting_batch FROM ingestion_jobs WHERE id=%s", (j,)).fetchone()
        assert row == ("immediate", False)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_reingest_all_script.py tests/test_worker_queue.py -v`
Expected: the new tests FAIL.

- [ ] **Step 3: Implement**

  1. `worker/queue.py` `enqueue(conn, document_id, model_versions=None, parse_mode="nightly")`. Both INSERT statements become:

```python
        """INSERT INTO ingestion_jobs (id, document_id, stage, status, model_versions, parse_mode)
           VALUES (%s, %s, NULL, 'queued', %s, %s)
           ON CONFLICT (document_id) WHERE status IN ('queued', 'running') DO NOTHING
           RETURNING id""",
        (job_id, document_id, Jsonb(model_versions or {}), parse_mode),
```

  and the `if existing:` branch becomes:

```python
    if existing:
        if parse_mode == "immediate":
            # "Parse now" on a document already waiting for the batch.
            conn.execute("""UPDATE ingestion_jobs SET parse_mode = 'immediate', awaiting_batch = false,
                                   updated_at = now() WHERE id = %s""", (existing[0],))
        return existing[0]
```

  2. `scripts/reingest_all.py`:
     - Add `--immediate` (`action="store_true"`, help: "parse now at full price instead of in the nightly batch; requires --ids").
     - In `main`, add `if args.immediate and args.ids is None: parser.error("--immediate requires --ids")` and pass `immediate=args.immediate`.
     - Change the signature to `reingest_all(ids=None, reparse=False, immediate=False)`.
     - Inside `if reparse:`, after the `UPDATE document_texts …` line, add `conn.execute("DELETE FROM parse_pages WHERE document_id = ANY(%s)", (doc_ids,))`.
     - Change the enqueue call to `enqueue(conn, doc_id, parse_mode="immediate" if immediate else "nightly")`.
     - Add `--immediate` to the docstring's Run examples.

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_reingest_all_script.py tests/test_worker_queue.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/scripts/reingest_all.py search-service/worker/queue.py search-service/tests/
git commit -m "feat(reingest): --immediate; --reparse clears the page store too"
```

**Checkpoint (Part C done):** with `PARSE_BATCH_ENABLED` unset, every sonnet page goes through the ladder in real time:
- a large document keeps its finished pages when it fails;
- oversized pages go as images;
- overflowing pages are recovered;
- refusals fall back to the text layer.

Part C can ship on its own.

---

# Part D — The nightly batch

How the parts fit together:
- The parse stage defers a nightly job: `queue.defer` puts it back in `queued` with `awaiting_batch=true`, and the claim skips it.
- `batch.tick()` runs once per worker loop:
  - at midnight Eastern it submits the pending pages of awaiting jobs;
  - every 10 minutes it collects finished batches, storing each reply as a `returned` page, and clears `awaiting_batch` when a document has nothing left in flight.
- The next claim runs the parse stage again. The ladder (C4) finishes the `returned` pages; recovery for a failed batch page happens there, in real time.

### Task D1: Queue: `defer`, and the claim skips awaiting jobs

**Files:**
- Modify: `search-service/worker/queue.py`
- Test: `search-service/tests/test_worker_queue.py`

- [ ] **Step 1: Write the failing tests.** Add to `class TestWorkerQueue`:

```python
    def _running_job(self, worker_test_db, parse_mode="nightly"):
        from worker import queue
        with psycopg.connect(worker_test_db) as conn:
            d = _insert_document(conn)
            j = queue.enqueue(conn, d, parse_mode=parse_mode)
            conn.execute("UPDATE ingestion_jobs SET attempts = 1 WHERE id = %s", (j,))
            conn.commit()
        assert queue.claim_job()[0] == j
        return d, j

    def _job(self, worker_test_db, j):
        with psycopg.connect(worker_test_db) as conn:
            return conn.execute("SELECT status, stage, attempts, awaiting_batch FROM ingestion_jobs WHERE id=%s",
                                (j,)).fetchone()

    def test_defer_requeues_awaiting_and_keeps_stage_and_attempts(self, worker_test_db):
        from worker import queue
        d, j = self._running_job(worker_test_db)
        assert queue.defer(j) is True
        assert self._job(worker_test_db, j) == ("queued", None, 1, True)

    def test_claim_skips_awaiting_jobs(self, worker_test_db):
        from worker import queue
        d, j = self._running_job(worker_test_db)
        queue.defer(j)
        assert queue.claim_job() is None

    def test_defer_of_an_immediate_job_requeues_it_for_real_time(self, worker_test_db):
        """'Parse now' landed while a nightly parse was deferring: no waiting."""
        from worker import queue
        d, j = self._running_job(worker_test_db, parse_mode="immediate")
        assert queue.defer(j) is False
        assert self._job(worker_test_db, j) == ("queued", None, 1, False)
        assert queue.claim_job()[0] == j

    def test_defer_of_an_immediate_job_with_a_page_in_a_batch_waits(self, worker_test_db):
        from worker import queue
        d, j = self._running_job(worker_test_db, parse_mode="immediate")
        with psycopg.connect(worker_test_db) as conn:
            conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key, status)
                            VALUES (%s, 'h', 1, 'k', 'submitted')""", (d,))
        assert queue.defer(j) is True
        assert queue.claim_job() is None

    def test_defer_does_nothing_to_a_job_that_is_not_running(self, worker_test_db):
        from worker import queue
        d, j = self._running_job(worker_test_db)
        queue.mark_done(j, "publish")
        assert queue.defer(j) is False
        assert self._job(worker_test_db, j)[0] == "done"
```

`clean_db` truncates `documents CASCADE`, and `parse_pages` references `documents`, so page rows are cleared between tests as well.

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_queue.py -v -k "defer or awaiting"`
Expected: FAIL with `AttributeError: module 'worker.queue' has no attribute 'defer'`.

- [ ] **Step 3: Implement.** In `worker/queue.py`:

  1. In `_CLAIM_SQL`, change `WHERE status = 'queued'` to `WHERE status = 'queued' AND NOT awaiting_batch`.
  2. Add the module-docstring line: "A deferred parse (`defer`) waits in queued with awaiting_batch=true; the claim skips it until worker/parsing/batch.py or an admin 'Re-ingest now' clears the flag."
  3. Add after `advance`:

```python
def defer(job_id) -> bool:
    """The parse stage is waiting for the nightly batch: back to queued, stage
    and attempts unchanged (nothing completed, nothing failed).

    awaiting_batch is set only for a nightly job, or for any job with a page
    still in a batch. An 'immediate' switch that landed mid-parse therefore
    re-queues the job for real time instead of parking it. Returns whether
    the job now waits."""
    with get_pool().connection() as conn:
        row = conn.execute(
            """UPDATE ingestion_jobs j
               SET status = 'queued', updated_at = now(),
                   awaiting_batch = (j.parse_mode = 'nightly' OR EXISTS (
                       SELECT 1 FROM parse_pages p
                       WHERE p.document_id = j.document_id AND p.status = 'submitted'))
               WHERE j.id = %s AND j.status = 'running'
               RETURNING j.awaiting_batch""",
            (job_id,),
        ).fetchone()
    return bool(row and row[0])
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_queue.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/queue.py search-service/tests/test_worker_queue.py
git commit -m "feat(queue): defer a job to the nightly batch; claim skips awaiting jobs"
```

### Task D2: Worker loop: the `'deferred'` outcome

**Files:**
- Modify: `search-service/worker/main.py`
- Test: `search-service/tests/test_worker_queue.py`

- [ ] **Step 1: Write the failing test.** Add to `class TestWorkerQueue`:

```python
    def test_deferred_outcome_parks_the_job(self, worker_test_db, monkeypatch):
        from worker import queue
        from worker.main import process_one_job
        with psycopg.connect(worker_test_db) as conn:
            d = _insert_document(conn)
            j = queue.enqueue(conn, d)
            conn.commit()
        monkeypatch.setattr("worker.main.run_stage", lambda stage, doc_id: "deferred")
        assert process_one_job() is True
        assert self._job(worker_test_db, j) == ("queued", None, 0, True)
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_queue.py -v -k deferred_outcome`
Expected: FAIL. The job is advanced to `stage='parse'` instead.

- [ ] **Step 3: Implement.** In `process_one_job`, add a branch before `elif next_stage == STAGE_ORDER[-1]:`:

```python
        elif outcome == "deferred":
            waiting = queue.defer(job_id)
            logger.info(f"job {job_id} doc {document_id}: parse "
                        f"{'waits for the nightly batch' if waiting else 're-queued for real time'}")
```

- [ ] **Step 4: Run to verify it passes**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_worker_queue.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/main.py search-service/tests/test_worker_queue.py
git commit -m "feat(worker): a deferred parse parks its job"
```

### Task D3: OpenRouter batch client

**Files:**
- Create: `search-service/worker/parsing/batch_client.py`
- Test: `search-service/tests/test_parse_batch_client.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_batch_client.py`:

```python
import json

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import batch_client, openrouter, policy


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def calls(monkeypatch):
    log, replies = [], []

    def request(method, url, headers=None, json=None, params=None, timeout=None):
        log.append({"method": method, "url": url, "json": json, "params": params, "headers": headers})
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(batch_client.requests, "request", request)
    monkeypatch.setattr(batch_client, "get_settings",
                        lambda: Settings(openrouter_api_key=SecretStr("sk-or-test")))
    return log, replies


def test_create_posts_routing_fields_before_requests(calls):
    log, replies = calls
    replies.append(Resp(200, {"id": "b1", "status": "validating"}))
    items = [{"custom_id": "p1", "body": policy.batch_message_params({"type": "url", "url": "u"})}]
    assert batch_client.create("anthropic/claude-sonnet-5.5", items)["id"] == "b1"
    sent = log[0]
    assert (sent["method"], sent["url"]) == ("POST", batch_client.API)
    assert list(sent["json"]) == ["endpoint", "model", "provider", "completion_window", "requests"]
    assert json.dumps(sent["json"]).index('"provider"') < json.dumps(sent["json"]).index('"requests"')
    assert sent["json"]["endpoint"] == "/v1/messages" and sent["json"]["provider"] == policy.PROVIDER
    assert sent["headers"]["Authorization"] == "Bearer sk-or-test"


def test_a_definite_rejection_carries_its_status(calls):
    log, replies = calls
    replies.append(Resp(400, {"error": {"message": "bad item"}}))
    with pytest.raises(batch_client.BatchAPIError, match="bad item") as exc:
        batch_client.create("r", [])
    assert exc.value.status == 400


@pytest.mark.parametrize("reply", [Resp(503, {}), Resp(429, {}), Resp(200, None),
                                   batch_client.requests.ConnectionError("reset")])
def test_an_unknown_outcome_has_no_status(calls, reply):
    log, replies = calls
    replies.append(reply)
    with pytest.raises(batch_client.BatchAPIError) as exc:
        batch_client.create("r", [])
    assert exc.value.status is None


def test_results_follow_has_more_and_last_id(calls):
    log, replies = calls
    replies += [Resp(200, {"data": [{"custom_id": "a"}], "has_more": True, "last_id": "a"}),
                Resp(200, {"data": [{"custom_id": "b"}], "has_more": False, "last_id": "b"})]
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a", "b"]
    assert log[1]["params"] == {"after": "a"}


def test_results_follow_a_next_cursor(calls):
    log, replies = calls
    replies += [Resp(200, {"data": [{"custom_id": "a"}], "next_cursor": "c2"}),
                Resp(200, {"data": [{"custom_id": "b"}]})]
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a", "b"]
    assert log[1]["params"] == {"after": "c2"}


def test_results_accept_a_bare_list(calls):
    log, replies = calls
    replies.append(Resp(200, [{"custom_id": "a"}]))
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a"]


def test_list_recent(calls):
    log, replies = calls
    replies.append(Resp(200, {"data": [{"id": "b1"}]}))
    assert batch_client.list_recent() == [{"id": "b1"}]
    assert log[0]["params"] == {"limit": 100}
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_client.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Write `worker/parsing/batch_client.py`**

```python
"""OpenRouter Batch API (POST/GET https://openrouter.ai/api/v1/batches).

BatchAPIError.status is the HTTP status of a definite rejection (a 4xx other
than 408/429): the batch was not created. It is None when the outcome is
unknown (network error, timeout, 408/429/5xx, unreadable body); a create may
then have succeeded, and batch.reconcile decides.

The result envelope and cursor names follow the probe (Task B2). Both the
has_more/last_id and the next_cursor forms are accepted.
"""
import requests

from app.config import get_settings
from worker.parsing import policy
from worker.parsing.openrouter import _auth_header, _error_detail

API = "https://openrouter.ai/api/v1/batches"
TERMINAL = {"completed", "ended", "failed", "expired", "cancelled"}


class BatchAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _call(method: str, url: str, **kw):
    try:
        r = requests.request(method, url, headers={"Authorization": _auth_header(get_settings())}, **kw)
    except requests.RequestException as exc:
        raise BatchAPIError(type(exc).__name__) from exc
    if r.status_code in (408, 429) or r.status_code >= 500:
        raise BatchAPIError(f"HTTP {r.status_code}")
    if r.status_code >= 400:
        detail = _error_detail(r)
        raise BatchAPIError(f"HTTP {r.status_code}: {detail}" if detail else f"HTTP {r.status_code}",
                            r.status_code)
    try:
        return r.json()
    except ValueError as exc:
        raise BatchAPIError(f"HTTP {r.status_code} with a non-JSON body") from exc


def body(route: str, items: list) -> dict:
    # OpenRouter rejects routing fields that come after `requests`: keep this order.
    return {"endpoint": "/v1/messages", "model": route, "provider": policy.PROVIDER,
            "completion_window": "24h", "requests": items}


def create(route: str, items: list) -> dict:
    return _call("POST", API, json=body(route, items), timeout=300)


def get(batch_id: str) -> dict:
    return _call("GET", f"{API}/{batch_id}", timeout=60)


def list_recent(limit: int = 100) -> list:
    b = _call("GET", API, params={"limit": limit}, timeout=60)
    return b.get("data", []) if isinstance(b, dict) else b


def results(batch_id: str):
    """Every result item, across pages, in whatever order OpenRouter returns them."""
    params = None
    while True:
        b = _call("GET", f"{API}/{batch_id}/results", params=params, timeout=120)
        data = b.get("data", []) if isinstance(b, dict) else b
        yield from data
        if not isinstance(b, dict) or not data:
            return
        cursor = b.get("next_cursor") or (b.get("last_id") if b.get("has_more") else None)
        if not cursor:
            return
        params = {"after": cursor}
```

If the probe (B2) recorded other envelope or cursor names, change `results` and its two pagination tests to the observed names, in this task.

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_client.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/batch_client.py search-service/tests/test_parse_batch_client.py
git commit -m "feat(parse): OpenRouter batch client"
```

### Task D4: The schedule and the pure helpers of `batch.py`

**Files:**
- Create: `search-service/worker/parsing/batch.py` (its first part; D5–D7 add the rest)
- Test: `search-service/tests/test_parse_batch.py`

- [ ] **Step 1: Write the failing tests** `tests/test_parse_batch.py`:

```python
from datetime import date, datetime, timezone

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import batch

S = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"))


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 12, 10, 4, 59), date(2026, 12, 9)),    # 23:59 EST
    (utc(2026, 12, 10, 5, 0), date(2026, 12, 10)),    # 00:00 EST
    (utc(2026, 3, 8, 4, 59), date(2026, 3, 7)),       # DST starts 2026-03-08 (EST, UTC-5)
    (utc(2026, 3, 8, 5, 0), date(2026, 3, 8)),
    (utc(2026, 3, 9, 4, 0), date(2026, 3, 9)),        # first EDT midnight: 04:00 UTC
    (utc(2026, 11, 1, 3, 59), date(2026, 10, 31)),    # DST ends 2026-11-01 (EDT, UTC-4)
    (utc(2026, 11, 1, 4, 0), date(2026, 11, 1)),
    (utc(2026, 11, 2, 5, 0), date(2026, 11, 2)),      # first EST midnight after: 05:00 UTC
])
def test_due_date_is_the_eastern_date_across_dst(now, expected):
    assert batch.due_date(now, S) == expected


def test_a_later_submit_time_belongs_to_the_date_it_starts():
    s = Settings(parse_batch_submit_local="01:30")
    assert batch.due_date(utc(2026, 12, 10, 6, 29), s) == date(2026, 12, 9)    # 01:29 EST
    assert batch.due_date(utc(2026, 12, 10, 6, 30), s) == date(2026, 12, 10)   # 01:30 EST


def test_body_reads_both_result_shapes():
    msg = {"model": "claude-sonnet-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": "t"}]}
    assert batch._body({"custom_id": "a", "response": {"status_code": 200, "body": msg}}) == (msg, None)
    assert batch._body({"custom_id": "a", "result": {"type": "succeeded", "message": msg}}) == (msg, None)


@pytest.mark.parametrize("item,problem", [
    (None, "missing from results"),
    ({"custom_id": "a", "error": {"message": "fetch failed"}}, "fetch failed"),
    ({"custom_id": "a", "response": {"status_code": 500, "body": {}}}, "HTTP 500"),
    ({"custom_id": "a", "result": {"type": "expired"}}, "expired"),
    ({"custom_id": "a"}, "unrecognised result item"),
])
def test_body_problems(item, problem):
    assert batch._body(item) == (None, problem)


def test_text_joins_text_blocks_only():
    assert batch._text({"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "a"},
                                    {"type": "text", "text": "b"}]}) == "ab"


@pytest.mark.parametrize("model,ok", [("claude-sonnet-5-5", True), ("claude-sonnet-5-5-20261101", True),
                                      ("anthropic/claude-sonnet-5.5", True), ("claude-sonnet-5", False),
                                      (None, False)])
def test_served_ok(model, ok):
    assert batch._served_ok(model, S) is ok


def test_apportion_by_tokens():
    assert batch._apportion(0.03, [100, 200]) == pytest.approx([0.01, 0.02])
    assert batch._apportion(0.02, [0, 0]) == pytest.approx([0.01, 0.01])
    assert batch._apportion(0.02, []) == []


def test_chunks_respect_the_byte_limit():
    items = [{"custom_id": str(i), "body": {"x": "y" * 100}} for i in range(5)]
    chunks = batch._chunks(items, max_bytes=300)
    assert [len(c) for c in chunks] == [2, 2, 1]
    assert [i for c in chunks for i in c] == items
    assert batch._chunks(items) == [items]


def test_when_reads_seconds_and_iso():
    assert batch._when(1765342800) == utc(2025, 12, 10, 5, 0)
    assert batch._when("2026-12-10T05:00:00Z") == utc(2026, 12, 10, 5, 0)
    assert batch._when(None) < utc(1970, 1, 2)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch.py -v`
Expected: FAIL with `ImportError: cannot import name 'batch'`.

- [ ] **Step 3: Write the first part of `worker/parsing/batch.py`**

```python
"""Nightly OpenRouter batch for parse pages (spec 5).

tick(), once per worker loop (worker/main.py):
  submit     once per Eastern date (due_date), when PARSE_BATCH_ENABLED
  release    when disabled (kill switch): waiting jobs with nothing in a batch
             go back to the claim and parse in real time
  reconcile  batch rows left 'submitting' by a crash or an unknown outcome
  collect    every parse_batch_poll_minutes: finished batches -> pages
             'returned'; batches older than parse_batch_stale_hours -> their
             pages to real time

The collector only stores replies (status 'returned'). The parse stage's
ladder finalizes them, so a batch page and a real-time page are finished by
the same code (spec 4.2).

awaiting_batch (spec 3.1): only queue.defer sets it. This module clears it
(_release, _to_real_time, release_all), and so does an admin 'Re-ingest now'.
A 'submitted' page is never sent again while its batch could still return it.
"""
import base64
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.db import get_pool
from worker.parsing import batch_client, pagefiles, policy
from worker.parsing.openrouter import FINISH

logger = logging.getLogger(__name__)

LOCK_KEY = 7_041_215_001               # pg advisory lock: one submitter at a time
MAX_BATCH_BYTES = 190 * 1024 * 1024    # OpenRouter accepts 200 MB per batch
RECONCILE_AFTER = timedelta(minutes=10)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_last_poll = float("-inf")


def due_date(now: datetime, settings) -> date:
    """The Eastern date whose batch is due at `now`. Shifting back by the
    submit time means a 01:30 submit belongs to the date it starts on, and a
    worker that was down at midnight catches up on its first loop."""
    local = now.astimezone(ZoneInfo(settings.parse_batch_timezone))
    h, m = (int(x) for x in settings.parse_batch_submit_local.split(":"))
    return (local - timedelta(hours=h, minutes=m)).date()


def _body(item):
    """(message, None) for a successful item, else (None, problem). Both result
    shapes are read: the OpenAI-style response/body and Anthropic's
    result/message. Keep the one the probe observed (Task B2) if you like;
    reading both costs nothing."""
    if item is None:
        return None, "missing from results"
    if item.get("error"):
        err = item["error"]
        return None, (err.get("message") if isinstance(err, dict) else str(err)) or "error"
    resp = item.get("response")
    if isinstance(resp, dict):
        if resp.get("status_code", 200) != 200:
            return None, f"HTTP {resp.get('status_code')}"
        return resp.get("body") or {}, None
    res = item.get("result")
    if isinstance(res, dict):
        if res.get("type") != "succeeded":
            return None, res.get("type") or "failed"
        return res.get("message") or {}, None
    return None, "unrecognised result item"


def _text(message: dict) -> str:
    return "".join(c.get("text", "") for c in message.get("content") or []
                   if isinstance(c, dict) and c.get("type") == "text")


def _served_ok(model, settings) -> bool:
    """The batch reply came from the pinned model: the OpenRouter slug, the
    Anthropic id, or the Anthropic id with a date suffix."""
    if not model:
        return False
    return (model == settings.parse_openrouter_model or model == settings.parse_model
            or model.startswith(settings.parse_model + "-"))


def _tokens(message: dict) -> int:
    u = message.get("usage") or {}
    return (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)


def _apportion(billed: float, weights: list) -> list:
    """The batch's billed cost spread over its pages by token count."""
    if not weights:
        return []
    total = sum(weights)
    if total <= 0:
        return [billed / len(weights)] * len(weights)
    return [billed * w / total for w in weights]


def _chunks(items: list, max_bytes: int | None = None) -> list:
    limit = MAX_BATCH_BYTES if max_bytes is None else max_bytes
    chunks, cur, size = [], [], 2
    for it in items:
        n = len(json.dumps(it)) + 2
        if cur and size + n > limit:
            chunks.append(cur)
            cur, size = [], 2
        cur.append(it)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def _when(value) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return _EPOCH
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch.py -v`
Expected: all PASS. (`test_chunks_respect_the_byte_limit`: each item serializes to about 140 bytes, so 300 bytes holds two.) If the arithmetic differs, compute `len(json.dumps(items[0])) + 2`, set `max_bytes` to fit exactly two, and keep the assertion.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/batch.py search-service/tests/test_parse_batch.py
git commit -m "feat(parse): batch schedule (Eastern date, DST-safe) and result helpers"
```

### Task D5: Submit

**Files:**
- Modify: `search-service/worker/parsing/batch.py`
- Test: `search-service/tests/test_parse_batch_db.py` (new; D6 and D7 add to it)

- [ ] **Step 1: Write the test module and the failing submit tests** `tests/test_parse_batch_db.py`:

```python
"""worker/parsing/batch.py against a scratch database, with OpenRouter faked."""
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from pydantic import SecretStr

from tests.conftest import _check_db_required

_check_db_required()
pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set")

_SUPERDB_URL = "postgresql://askwri:password@localhost:5432/postgres"
_TEST_DB = "askwri_parse_batch_test"
_TEST_DB_URL = f"postgresql://askwri:password@localhost:5432/{_TEST_DB}"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NIGHT = datetime(2026, 12, 11, 5, 1, tzinfo=timezone.utc)      # 00:01 EST, 2026-12-11


@pytest.fixture(scope="module")
def db():
    with psycopg.connect(_SUPERDB_URL, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
        c.execute(f"CREATE DATABASE {_TEST_DB}")
    env = {**os.environ, "DATABASE_URL": _TEST_DB_URL, "DATABASE_SSL": "false", "DOTENV_CONFIG_PATH": ""}
    result = subprocess.run(["npm", "run", "migration:run"], cwd=_REPO_ROOT, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, f"migration:run failed:\n{result.stdout}\n{result.stderr}"
    yield _TEST_DB_URL
    with psycopg.connect(_SUPERDB_URL, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {_TEST_DB} WITH (FORCE)")


class FakeOpenRouter:
    def __init__(self):
        self.created, self.batches, self.items, self.listing, self.fail = [], {}, {}, [], None

    def create(self, route, items):
        if self.fail:
            raise self.fail
        bid = f"or-{len(self.created) + 1}"
        self.created.append((route, items))
        self.batches[bid] = {"id": bid, "status": "in_progress"}
        return {"id": bid}

    def get(self, bid):
        return self.batches[bid]

    def results(self, bid):
        return iter(self.items.get(bid, []))

    def list_recent(self, limit=100):
        return self.listing


@pytest.fixture
def env(db, monkeypatch):
    os.environ["DATABASE_URL"] = db
    from app.config import Settings, get_settings
    get_settings.cache_clear()
    import app.db as _db
    _db._pool = None
    with psycopg.connect(db) as conn:
        conn.execute("TRUNCATE parse_batches, parse_pages, ingestion_jobs, documents CASCADE")
    from worker.parsing import batch, batch_client, pagefiles
    fake = FakeOpenRouter()
    for name in ("create", "get", "results", "list_recent"):
        monkeypatch.setattr(batch_client, name, getattr(fake, name))
    monkeypatch.setattr(pagefiles, "url", lambda key: f"https://s3.example/{key}")
    monkeypatch.setattr(pagefiles, "get", lambda key: b"%PDF-" + key.encode())
    settings = {"value": Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"),
                                  parse_batch_enabled=True)}
    monkeypatch.setattr(batch, "get_settings", lambda: settings["value"])
    monkeypatch.setattr(batch, "_last_poll", float("-inf"))

    def configure(**kw):
        settings["value"] = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"),
                                     parse_batch_enabled=True, **kw)
    yield batch, fake, configure, db
    if _db._pool is not None:
        _db._pool.close()
    _db._pool = None


def seed(db, pages=3, awaiting=True, doc_status="draft", oversized=(), job_status="queued", parse_mode="nightly"):
    with psycopg.connect(db) as conn:
        d = uuid.uuid4()
        conn.execute("INSERT INTO documents (id, external_id, s3_key, status) VALUES (%s,%s,%s,%s)",
                     (d, f"ext-{d}", f"documents/{d}.pdf", doc_status))
        conn.execute("""INSERT INTO ingestion_jobs (document_id, status, awaiting_batch, parse_mode)
                        VALUES (%s, %s, %s, %s)""", (d, job_status, awaiting, parse_mode))
        for n in range(1, pages + 1):
            conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key, oversized)
                            VALUES (%s, 'h', %s, %s, %s)""", (d, n, f"pages/{d}/{n}.pdf", n in oversized))
    return d


def q(db, sql, *params):
    with psycopg.connect(db) as conn:
        return conn.execute(sql, params).fetchall()


def page_states(db, d):
    return [r[0] for r in q(db, "SELECT status FROM parse_pages WHERE document_id=%s ORDER BY page_number", d)]


def job(db, d):
    return q(db, "SELECT status, awaiting_batch, parse_mode FROM ingestion_jobs WHERE document_id=%s", d)[0]


def test_submits_pending_pages_of_waiting_jobs_once_per_night(env):
    batch, fake, configure, db = env
    d = seed(db, 3)
    assert batch.submit(NIGHT) == 3
    (route, items), = fake.created
    ids = {str(r[0]) for r in q(db, "SELECT id FROM parse_pages WHERE document_id=%s", d)}
    assert {i["custom_id"] for i in items} == ids
    assert items[0]["body"]["messages"][0]["content"][0] == {
        "type": "document", "source": {"type": "url", "url": f"https://s3.example/pages/{d}/1.pdf"}}
    assert page_states(db, d) == ["submitted"] * 3
    assert q(db, "SELECT status, openrouter_batch_id, request_count FROM parse_batches") == [("submitted", "or-1", 3)]
    assert batch.submit(NIGHT + timedelta(hours=3)) == 0
    assert len(fake.created) == 1


def test_inline_transport_sends_the_page_bytes(env):
    batch, fake, configure, db = env
    configure(parse_batch_file_transport="inline")
    seed(db, 1)
    batch.submit(NIGHT)
    src = fake.created[0][1][0]["body"]["messages"][0]["content"][0]["source"]
    assert src["type"] == "base64" and src["media_type"] == "application/pdf"


def test_oversized_not_waiting_and_withdrawn_are_not_sent(env):
    batch, fake, configure, db = env
    big = seed(db, 2, oversized={2})
    idle = seed(db, 1, awaiting=False)
    gone = seed(db, 1, doc_status="withdrawn")
    batch.submit(NIGHT)
    sent = len(fake.created[0][1])
    assert sent == 1 and page_states(db, big) == ["submitted", "pending"]
    assert page_states(db, idle) == ["pending"]
    assert page_states(db, gone) == [] and job(db, gone)[0] == "done"   # orphan closed


def test_a_quiet_night_records_an_empty_batch(env):
    batch, fake, configure, db = env
    assert batch.submit(NIGHT) == 0
    assert fake.created == [] and q(db, "SELECT status FROM parse_batches") == [("empty",)]


def test_the_cap_holds_the_rest_and_held_pages_go_first_next_night(env):
    batch, fake, configure, db = env
    configure(parse_batch_max_pages=2)
    a = seed(db, 3)
    batch.submit(NIGHT)
    assert page_states(db, a) == ["submitted", "submitted", "pending"]
    assert q(db, "SELECT held_by_cap FROM parse_pages WHERE document_id=%s AND page_number=3", a) == [(True,)]
    b = seed(db, 2)
    batch.submit(NIGHT + timedelta(days=1))
    assert page_states(db, a)[2] == "submitted"
    assert page_states(db, b) == ["submitted", "pending"]


def test_a_rejected_submit_sends_its_documents_to_real_time(env):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 400: bad", status=400)
    d = seed(db, 2)
    batch.submit(NIGHT)
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]


def test_an_unknown_submit_outcome_is_left_for_reconcile(env):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("ReadTimeout")
    d = seed(db, 2)
    batch.submit(NIGHT)
    assert page_states(db, d) == ["submitted", "submitted"]
    assert q(db, "SELECT status FROM parse_batches") == [("submitting",)]


def test_items_over_the_size_limit_go_in_more_than_one_batch(env, monkeypatch):
    batch, fake, configure, db = env
    configure(parse_batch_file_transport="inline")
    monkeypatch.setattr(batch, "MAX_BATCH_BYTES", 3000)
    d = seed(db, 3)
    batch.submit(NIGHT)
    assert len(fake.created) >= 2
    rows = q(db, "SELECT status, request_count FROM parse_batches ORDER BY created_at")
    assert all(s == "submitted" for s, _ in rows) and sum(n for _, n in rows) == 3
    assert q(db, "SELECT count(DISTINCT batch_id) FROM parse_pages WHERE document_id=%s", d)[0][0] == len(rows)
```

The inline item for one page is about 1.4 KB of JSON (most of it the prompt), so a 3,000-byte limit holds two items. If `len(fake.created)` comes out as 1, lower `MAX_BATCH_BYTES` in the test to just above one item's size, and keep the assertion.

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_db.py -v`
Expected: FAIL with `AttributeError: module 'worker.parsing.batch' has no attribute 'submit'`.

- [ ] **Step 3: Add submit to `batch.py`** (append):

```python
# A document's current pages that a batch has not finished. Oversized pages
# never go in a batch, so a pending oversized page does not hold a job back.
_STILL_WAITING = """EXISTS (
    SELECT 1 FROM parse_pages p JOIN documents d ON d.id = p.document_id
    WHERE p.document_id = j.document_id
      AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)
      AND (p.status = 'submitted' OR (p.status = 'pending' AND NOT p.oversized)))"""

_SELECT_PENDING = """
    SELECT p.id, p.s3_key FROM parse_pages p
    JOIN documents d ON d.id = p.document_id
    JOIN ingestion_jobs j ON j.document_id = p.document_id
         AND j.status = 'queued' AND j.awaiting_batch
    WHERE p.status = 'pending' AND NOT p.oversized AND d.status <> 'withdrawn'
      AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)
    ORDER BY p.held_by_cap DESC, j.created_at, p.document_id, p.page_number
    FOR UPDATE OF p SKIP LOCKED"""


def _close_orphans(conn) -> None:
    """Waiting jobs whose document was deleted or withdrawn: done, pages dropped."""
    rows = conn.execute(
        """UPDATE ingestion_jobs j SET status = 'done', awaiting_batch = false, updated_at = now()
           WHERE j.status = 'queued' AND j.awaiting_batch
             AND (j.document_id IS NULL OR EXISTS (
                  SELECT 1 FROM documents d WHERE d.id = j.document_id AND d.status = 'withdrawn'))
           RETURNING j.document_id""").fetchall()
    ids = [r[0] for r in rows if r[0] is not None]
    if ids:
        conn.execute("DELETE FROM parse_pages WHERE document_id = ANY(%s) AND status IN ('pending', 'returned')",
                     (ids,))
    if rows:
        logger.info("batch: closed %d waiting jobs whose document was deleted or withdrawn", len(rows))


def _to_real_time(conn, document_ids, reason: str) -> None:
    ids = list(set(document_ids))
    if not ids:
        return
    conn.execute("""UPDATE ingestion_jobs SET parse_mode = 'immediate', awaiting_batch = false, updated_at = now()
                    WHERE status = 'queued' AND document_id = ANY(%s)""", (ids,))
    logger.warning("batch: %d documents go to real time (%s)", len(ids), reason)


def _release(conn, document_ids) -> int:
    """Clear awaiting_batch for documents with nothing left for a batch."""
    return conn.execute(
        f"""UPDATE ingestion_jobs j SET awaiting_batch = false, updated_at = now()
            WHERE j.status = 'queued' AND j.awaiting_batch AND j.document_id = ANY(%s)
              AND NOT {_STILL_WAITING}""", (list(set(document_ids)),)).rowcount


def _unsend(conn, batch_row_id, reason: str, status: str) -> None:
    """A batch that will not return: its pages back to pending, their documents
    to real time, the row closed with `status` (abandoned | orphaned)."""
    docs = [r[0] for r in conn.execute(
        "SELECT DISTINCT document_id FROM parse_pages WHERE batch_id = %s AND status = 'submitted'",
        (batch_row_id,)).fetchall()]
    conn.execute("""UPDATE parse_pages SET status = 'pending', batch_id = NULL, error = %s, updated_at = now()
                    WHERE batch_id = %s AND status = 'submitted'""", (f"batch: {reason}"[:2000], batch_row_id))
    conn.execute("UPDATE parse_batches SET status = %s, error = %s, completed_at = now() WHERE id = %s",
                 (status, reason[:2000], batch_row_id))
    _to_real_time(conn, docs, reason)


def _item(page_id, key: str, transport: str) -> dict:
    if transport == "inline":
        source = {"type": "base64", "media_type": "application/pdf",
                  "data": base64.b64encode(pagefiles.get(key)).decode()}
    else:
        source = {"type": "url", "url": pagefiles.url(key)}
    return {"custom_id": str(page_id), "body": policy.batch_message_params(source)}


def _post(row_id, items: list, route: str) -> None:
    try:
        created = batch_client.create(route, items)
    except batch_client.BatchAPIError as exc:
        if exc.status is None:
            logger.error("batch %s: submit outcome unknown (%s); reconcile decides", row_id, exc)
            return
        with get_pool().connection() as conn:
            _unsend(conn, row_id, f"submit rejected: {exc}", "abandoned")
        return
    with get_pool().connection() as conn:
        conn.execute("""UPDATE parse_batches SET openrouter_batch_id = %s, status = 'submitted', submitted_at = now()
                        WHERE id = %s""", (created["id"], row_id))
    logger.info("batch %s: submitted %d pages as %s", row_id, len(items), created["id"])


def submit(now: datetime) -> int:
    """Send tonight's batch if it is due and not yet sent. Returns pages sent.

    The claim (date check, page selection, rows marked 'submitted') commits in
    one transaction under an advisory lock, BEFORE the POST. A crash after it
    leaves a 'submitting' row that reconcile() resolves."""
    s = get_settings()
    day = due_date(now, s)
    with get_pool().connection() as conn:
        with conn.transaction():
            if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
                return 0
            if conn.execute("SELECT 1 FROM parse_batches WHERE eastern_date = %s LIMIT 1", (day,)).fetchone():
                return 0
            _close_orphans(conn)
            rows = conn.execute(_SELECT_PENDING).fetchall()
            take, held = rows[:s.parse_batch_max_pages], rows[s.parse_batch_max_pages:]
            if held:
                conn.execute("UPDATE parse_pages SET held_by_cap = true WHERE id = ANY(%s)", ([r[0] for r in held],))
            if not take:
                conn.execute("INSERT INTO parse_batches (eastern_date, status) VALUES (%s, 'empty')", (day,))
                return 0
            first = conn.execute(
                """INSERT INTO parse_batches (eastern_date, status, request_count)
                   VALUES (%s, 'submitting', %s) RETURNING id""", (day, len(take))).fetchone()[0]
            conn.execute("""UPDATE parse_pages SET status = 'submitted', batch_id = %s, held_by_cap = false,
                                   updated_at = now() WHERE id = ANY(%s)""", (first, [r[0] for r in take]))
    if held:
        logger.warning("batch %s: %d pages over PARSE_BATCH_MAX_PAGES=%d wait for the next night",
                       day, len(held), s.parse_batch_max_pages)
    chunks = _chunks([_item(pid, key, s.parse_batch_file_transport) for pid, key in take])
    row_ids = [first]
    if len(chunks) > 1:
        with get_pool().connection() as conn:
            conn.execute("UPDATE parse_batches SET request_count = %s WHERE id = %s", (len(chunks[0]), first))
            for chunk in chunks[1:]:
                extra = conn.execute(
                    """INSERT INTO parse_batches (eastern_date, status, request_count)
                       VALUES (%s, 'submitting', %s) RETURNING id""", (day, len(chunk))).fetchone()[0]
                conn.execute("UPDATE parse_pages SET batch_id = %s WHERE id = ANY(%s::uuid[])",
                             (extra, [it["custom_id"] for it in chunk]))
                row_ids.append(extra)
    for row_id, chunk in zip(row_ids, chunks):
        _post(row_id, chunk, s.parse_batch_route)
    return len(take)
```

An exception while building items (a failed presign or S3 read) propagates to `tick`'s caller and is logged. Its rows stay `submitting`, and `reconcile` sends the pages to real time ten minutes later.

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_db.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/batch.py search-service/tests/test_parse_batch_db.py
git commit -m "feat(parse): nightly batch submit (once per Eastern date, cap, orphans, chunking)"
```

### Task D6: Collect, the 30-hour rule, and reconcile

**Files:**
- Modify: `search-service/worker/parsing/batch.py`
- Test: `search-service/tests/test_parse_batch_db.py`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_parse_batch_db.py`):

```python
def msg(text="page text", stop="end_turn", model="claude-sonnet-5-5", tin=100, tout=50):
    return {"model": model, "stop_reason": stop, "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": tin, "output_tokens": tout}}


def ok_item(page_id, m=None):
    return {"custom_id": str(page_id), "response": {"status_code": 200, "body": m or msg()}}


def page_ids(db, d):
    return [r[0] for r in q(db, "SELECT id FROM parse_pages WHERE document_id=%s ORDER BY page_number", d)]


def finish_batch(fake, bid, items, cost=0.03):
    fake.batches[bid] = {"id": bid, "status": "completed", "usage": {"cost": cost}}
    fake.items[bid] = items


def test_collect_matches_by_custom_id_in_any_order_and_apportions_cost(env):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p2, msg("two", tin=200, tout=100)), ok_item(p1, msg("one"))])
    batch.collect(NIGHT + timedelta(hours=2))
    rows = q(db, """SELECT text, finish, attempts, cost, input_tokens FROM parse_pages
                    WHERE document_id=%s ORDER BY page_number""", d)
    assert [(r[0], r[1], r[2], r[4]) for r in rows] == [("one", "stop", 1, 100), ("two", "stop", 1, 200)]
    assert [float(r[3]) for r in rows] == pytest.approx([0.01, 0.02])
    assert page_states(db, d) == ["returned", "returned"]
    assert q(db, "SELECT status, billed_cost FROM parse_batches")[0][0] == "collected"
    assert job(db, d) == ("queued", False, "nightly")      # claimable again


def test_a_truncated_or_refused_reply_is_stored_for_the_ladder(env):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1, msg("half", stop="max_tokens")), ok_item(p2, msg("", stop="refusal"))])
    batch.collect(NIGHT + timedelta(hours=2))
    assert [r[0] for r in q(db, "SELECT finish FROM parse_pages WHERE document_id=%s ORDER BY page_number", d)] \
        == ["length", "refusal"]


def test_a_failed_item_goes_back_once_then_to_real_time(env):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1), {"custom_id": str(p2), "error": {"message": "fetch failed"}}])
    batch.collect(NIGHT + timedelta(hours=2))
    assert page_states(db, d) == ["returned", "pending"]
    assert job(db, d)[1] is True                            # still waiting: next night
    batch.submit(NIGHT + timedelta(days=1))
    finish_batch(fake, "or-2", [])                          # missing this time
    batch.collect(NIGHT + timedelta(days=1, hours=2))
    row = q(db, "SELECT status, finish, error FROM parse_pages WHERE id=%s", p2)[0]
    assert row[0] == "returned" and row[1] is None and row[2].startswith("batch: missing")
    assert job(db, d)[1] is False


def test_a_reply_from_another_model_is_never_stored(env):
    batch, fake, configure, db = env
    d = seed(db, 1)
    batch.submit(NIGHT)
    p1, = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1, msg("x", model="some-other-model"))])
    batch.collect(NIGHT + timedelta(hours=2))
    row = q(db, "SELECT status, text, error FROM parse_pages WHERE id=%s", p1)[0]
    assert row[0] == "pending" and row[1] is None and "some-other-model" in row[2]


def test_a_job_with_only_oversized_pages_left_is_released(env):
    batch, fake, configure, db = env
    d = seed(db, 2, oversized={2})
    batch.submit(NIGHT)
    p1, _ = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1)])
    batch.collect(NIGHT + timedelta(hours=2))
    assert job(db, d)[1] is False


def test_a_running_batch_is_left_alone_until_30_hours_then_goes_to_real_time(env):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET submitted_at = %s", (NIGHT,))
    batch.collect(NIGHT + timedelta(hours=29))
    assert page_states(db, d) == ["submitted", "submitted"]
    batch.collect(NIGHT + timedelta(hours=31))
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches")[0][0] == "abandoned"


def test_collect_survives_one_bad_batch(env, monkeypatch):
    batch, fake, configure, db = env
    a = seed(db, 1)
    batch.submit(NIGHT)
    b = seed(db, 1)
    batch.submit(NIGHT + timedelta(days=1))
    finish_batch(fake, "or-2", [ok_item(page_ids(db, b)[0])])
    real_get = fake.get
    monkeypatch.setattr(batch.batch_client, "get",
                        lambda bid: (_ for _ in ()).throw(RuntimeError("boom")) if bid == "or-1" else real_get(bid))
    batch.collect(NIGHT + timedelta(days=1, hours=2))
    assert page_states(db, a) == ["submitted"] and page_states(db, b) == ["returned"]


def _stuck(db, minutes_ago):
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET created_at = %s", (NIGHT - timedelta(minutes=minutes_ago),))


def test_reconcile_links_the_batch_openrouter_did_create(env):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("ReadTimeout")
    d = seed(db, 2)
    batch.submit(NIGHT)
    _stuck(db, 11)
    fake.listing = [{"id": "or-9", "request_counts": {"total": 2}, "created_at": NIGHT.isoformat()},
                    {"id": "or-8", "request_counts": {"total": 5}, "created_at": NIGHT.isoformat()}]
    batch.reconcile(NIGHT)
    assert q(db, "SELECT status, openrouter_batch_id FROM parse_batches") == [("submitted", "or-9")]
    assert page_states(db, d) == ["submitted", "submitted"]


def test_reconcile_orphans_a_batch_that_was_never_created(env):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("ReadTimeout")
    d = seed(db, 2)
    batch.submit(NIGHT)
    batch.reconcile(NIGHT)                                  # too recent: untouched
    assert q(db, "SELECT status FROM parse_batches") == [("submitting",)]
    _stuck(db, 11)
    batch.reconcile(NIGHT)
    assert q(db, "SELECT status FROM parse_batches") == [("orphaned",)]
    assert page_states(db, d) == ["pending", "pending"] and job(db, d)[2] == "immediate"
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_db.py -v`
Expected: the new tests FAIL with `AttributeError: … 'collect'` / `'reconcile'`.

- [ ] **Step 3: Append to `batch.py`**

```python
def _apply(row_id, items: dict, billed: float, s) -> None:
    """Store a finished batch's replies as 'returned' pages for the ladder."""
    with get_pool().connection() as conn:
        pages = conn.execute(
            "SELECT id, document_id, error FROM parse_pages WHERE batch_id = %s AND status = 'submitted'",
            (row_id,)).fetchall()
        got, failed = [], 0
        for page_id, _doc, prior_error in pages:
            message, problem = _body(items.get(str(page_id)))
            if message is not None and not _served_ok(message.get("model"), s):
                message, problem = None, f"served {message.get('model')!r}"
            if message is None:
                failed += 1
                if (prior_error or "").startswith("batch:"):
                    # Second failure: real time takes it; the ladder starts fresh.
                    conn.execute("""UPDATE parse_pages SET status = 'returned', text = NULL, finish = NULL,
                                           error = %s, updated_at = now() WHERE id = %s""",
                                 (f"batch: {problem}"[:2000], page_id))
                else:
                    conn.execute("""UPDATE parse_pages SET status = 'pending', batch_id = NULL, error = %s,
                                           updated_at = now() WHERE id = %s""",
                                 (f"batch: {problem}"[:2000], page_id))
                continue
            got.append((page_id, message))
        for (page_id, message), cost in zip(got, _apportion(billed, [_tokens(m) for _, m in got])):
            usage = message.get("usage") or {}
            stop = message.get("stop_reason")
            conn.execute(
                """UPDATE parse_pages SET status = 'returned', text = %s, finish = %s, attempts = attempts + 1,
                          input_tokens = %s, output_tokens = %s, cost = %s, error = NULL, updated_at = now()
                   WHERE id = %s""",
                (_text(message), FINISH.get(stop, stop or "unknown"), usage.get("input_tokens"),
                 usage.get("output_tokens"), cost, page_id))
        conn.execute("UPDATE parse_batches SET status = 'collected', billed_cost = %s, completed_at = now() "
                     "WHERE id = %s", (billed, row_id))
        released = _release(conn, [p[1] for p in pages])
    logger.info("batch %s: %d returned, %d failed, billed $%.4f; %d documents ready",
                row_id, len(got), failed, billed, released)


def collect(now: datetime) -> None:
    s = get_settings()
    stale_before = now - timedelta(hours=s.parse_batch_stale_hours)
    with get_pool().connection() as conn:
        open_rows = conn.execute("""SELECT id, openrouter_batch_id, submitted_at FROM parse_batches
                                    WHERE status = 'submitted' ORDER BY submitted_at""").fetchall()
    for row_id, ob_id, submitted_at in open_rows:
        try:
            stale = submitted_at < stale_before
            try:
                b = batch_client.get(ob_id)
            except batch_client.BatchAPIError:
                if not stale:
                    raise
                b = {}
            if b.get("status") in batch_client.TERMINAL:
                items = {str(it.get("custom_id")): it for it in batch_client.results(ob_id)}
                _apply(row_id, items, float((b.get("usage") or {}).get("cost") or 0.0), s)
            elif stale:
                with get_pool().connection() as conn:
                    _unsend(conn, row_id, f"not returned within {s.parse_batch_stale_hours}h", "abandoned")
        except Exception:  # noqa: BLE001: one bad batch never blocks the others
            logger.exception("batch %s (%s): collect failed; retrying at the next poll", row_id, ob_id)


def reconcile(now: datetime) -> None:
    """Rows still 'submitting' after RECONCILE_AFTER: link the OpenRouter batch
    that was created, or, if there is none, send their pages to real time."""
    with get_pool().connection() as conn:
        stuck = conn.execute("""SELECT id, request_count, created_at FROM parse_batches
                                WHERE status = 'submitting' AND created_at < %s""",
                             (now - RECONCILE_AFTER,)).fetchall()
        if not stuck:
            return
        known = {r[0] for r in conn.execute(
            "SELECT openrouter_batch_id FROM parse_batches WHERE openrouter_batch_id IS NOT NULL").fetchall()}
    listing = batch_client.list_recent()
    for row_id, count, created_at in stuck:
        found = [b for b in listing
                 if b.get("id") not in known
                 and (b.get("request_counts") or {}).get("total") == count
                 and _when(b.get("created_at")) >= created_at - timedelta(minutes=2)]
        with get_pool().connection() as conn:
            if len(found) == 1:
                conn.execute("""UPDATE parse_batches SET openrouter_batch_id = %s, status = 'submitted',
                                       submitted_at = %s WHERE id = %s""",
                             (found[0]["id"], _when(found[0].get("created_at")), row_id))
                known.add(found[0]["id"])
                logger.warning("batch %s: submit confirmed late as %s", row_id, found[0]["id"])
            else:
                _unsend(conn, row_id, "submit not confirmed and no matching OpenRouter batch", "orphaned")
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch_db.py tests/test_parse_batch.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/batch.py search-service/tests/test_parse_batch_db.py
git commit -m "feat(parse): collect batch replies, the 30-hour rule, submit reconciliation"
```

### Task D7: `tick()`, the kill switch, and the worker loop

**Files:**
- Modify: `search-service/worker/parsing/batch.py`
- Modify: `search-service/worker/main.py`
- Test: `search-service/tests/test_parse_batch_db.py`, `search-service/tests/test_parse_batch.py`

- [ ] **Step 1: Write the failing tests.** Append to `tests/test_parse_batch_db.py`:

```python
def test_kill_switch_releases_waiting_jobs_but_not_pages_in_a_batch(env):
    batch, fake, configure, db = env
    in_batch = seed(db, 1)
    batch.submit(NIGHT)
    waiting = seed(db, 1)
    configure(parse_batch_enabled=False)
    batch.tick(NIGHT + timedelta(days=1))
    assert len(fake.created) == 1                           # nothing new submitted
    assert job(db, waiting)[1] is False                     # parses in real time on the next claim
    assert job(db, in_batch)[1] is True                     # still waits for its batch
    p, = page_ids(db, in_batch)
    finish_batch(fake, "or-1", [ok_item(p)])
    batch._last_poll = float("-inf")                        # the env fixture restores it
    batch.tick(NIGHT + timedelta(days=1, hours=1))          # collection continues while switched off
    assert page_states(db, in_batch) == ["returned"] and job(db, in_batch)[1] is False


def test_tick_submits_then_collects(env):
    batch, fake, configure, db = env
    d = seed(db, 1)
    batch.tick(NIGHT)
    assert len(fake.created) == 1
    finish_batch(fake, "or-1", [ok_item(page_ids(db, d)[0])])
    batch._last_poll = float("-inf")
    batch.tick(NIGHT + timedelta(hours=1))
    assert page_states(db, d) == ["returned"]
```

Append to `tests/test_parse_batch.py`:

```python
def test_tick_does_nothing_under_pypdf(monkeypatch):
    monkeypatch.setattr(batch, "get_settings", lambda: Settings(parse_backend="pypdf"))
    monkeypatch.setattr(batch, "submit", lambda now: pytest.fail("must not submit"))
    monkeypatch.setattr(batch, "collect", lambda now: pytest.fail("must not collect"))
    batch.tick()


def test_tick_polls_at_most_every_poll_interval(monkeypatch):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_batch_enabled=True)
    monkeypatch.setattr(batch, "get_settings", lambda: s)
    monkeypatch.setattr(batch, "_last_poll", float("-inf"))
    monkeypatch.setattr(batch, "submit", lambda now: 0)
    polls = []
    monkeypatch.setattr(batch, "reconcile", lambda now: None)
    monkeypatch.setattr(batch, "collect", lambda now: polls.append(now))
    clock = iter([1000.0, 1001.0, 1000.0 + s.parse_batch_poll_minutes * 60])
    monkeypatch.setattr(batch.time, "monotonic", lambda: next(clock))
    batch.tick()
    batch.tick()
    batch.tick()
    assert len(polls) == 2


def test_run_tick_survives_a_batch_failure(monkeypatch):
    from worker import main
    monkeypatch.setattr(main, "_embed_sweep_tick", lambda: None)
    monkeypatch.setattr(main, "get_settings", lambda: Settings(reclassify_poll_first=False))
    monkeypatch.setattr(main.queue, "reap_stale_jobs", lambda conn, minutes: [])
    monkeypatch.setattr(main, "get_pool", lambda: type("P", (), {"connection": lambda self: __import__("contextlib").nullcontext(None)})())
    monkeypatch.setattr(main.intake_s3, "sweep", lambda: False)
    monkeypatch.setattr(main, "process_one_job", lambda: False)
    monkeypatch.setattr(main.batch, "tick", lambda: (_ for _ in ()).throw(RuntimeError("openrouter down")))
    assert main.run_tick() is False
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch.py tests/test_parse_batch_db.py -v -k "tick or kill"`
Expected: FAIL with `AttributeError: … 'tick'` and `module 'worker.main' has no attribute 'batch'`.

- [ ] **Step 3: Implement.** Append to `batch.py`:

```python
def release_all() -> int:
    """Kill switch (PARSE_BATCH_ENABLED=false): waiting jobs with no page in a
    batch go back to the claim; the parse stage then parses them in real time.
    Pages already in a batch keep waiting for it; collection continues."""
    with get_pool().connection() as conn:
        n = conn.execute(
            """UPDATE ingestion_jobs j SET awaiting_batch = false, updated_at = now()
               WHERE j.status = 'queued' AND j.awaiting_batch
                 AND NOT EXISTS (SELECT 1 FROM parse_pages p
                                 WHERE p.document_id = j.document_id AND p.status = 'submitted')""").rowcount
    if n:
        logger.warning("batch disabled: %d waiting jobs released to real time", n)
    return n


def tick(now: datetime | None = None) -> None:
    global _last_poll
    s = get_settings()
    if s.parse_backend != "sonnet":
        return
    now = now or datetime.now(timezone.utc)
    if s.parse_batch_enabled:
        submit(now)
    else:
        release_all()
    if time.monotonic() - _last_poll >= s.parse_batch_poll_minutes * 60:
        _last_poll = time.monotonic()
        reconcile(now)
        collect(now)
```

In `worker/main.py`:
  1. Add `from worker.parsing import batch  # noqa: E402` after the `from worker import intake_s3, queue` line.
  2. In `run_tick`, after the intake-sweep `try/except` and before `worked = process_one_job()`, add:

```python
    try:
        batch.tick()
    except Exception:  # noqa: BLE001
        logger.exception("parse batch tick failed — continuing poll loop")
```

  3. Add this line to `run_tick`'s docstring order list: "3b. Nightly parse batch tick (submit at midnight Eastern, collect every 10 minutes)".

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_parse_batch.py tests/test_parse_batch_db.py tests/test_worker_queue.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/parsing/batch.py search-service/worker/main.py search-service/tests/
git commit -m "feat(worker): nightly batch tick in the poll loop; kill switch releases waiting jobs"
```

### Task D8: Intake reads the parse mode from S3 object metadata

**Files:**
- Modify: `search-service/worker/intake_s3.py`
- Test: `search-service/tests/test_intake_parse_mode.py` (new)

- [ ] **Step 1: Write the failing tests** `tests/test_intake_parse_mode.py`:

```python
import contextlib

import pytest

from app.config import Settings
from worker import intake_s3


class FakeS3:
    def __init__(self, metadata):
        self.metadata = metadata

    def list_objects_v2(self, **kw):
        return {"Contents": [{"Key": "intake/a.pdf"}], "IsTruncated": False}

    def get_object(self, Bucket, Key):
        class Body:
            def read(self):
                return b"%PDF-a"
        return {"Body": Body(), "Metadata": self.metadata}

    def copy_object(self, **kw):
        pass

    def delete_object(self, **kw):
        pass


@pytest.mark.parametrize("metadata,mode", [({"parse-mode": "immediate"}, "immediate"),
                                           ({}, "nightly"), ({"parse-mode": "later"}, "nightly")])
def test_sweep_passes_the_objects_parse_mode(monkeypatch, metadata, mode):
    import boto3
    seen = []
    monkeypatch.setattr(boto3, "client", lambda name: FakeS3(metadata))
    monkeypatch.setattr(intake_s3, "get_settings", lambda: Settings(documents_s3_bucket="b"))
    monkeypatch.setattr(intake_s3, "get_pool",
                        lambda: type("P", (), {"connection": lambda self: contextlib.nullcontext(None)})())
    monkeypatch.setattr(intake_s3, "_register",
                        lambda conn, filename, content, parse_mode="nightly": seen.append(parse_mode) or "new")
    assert intake_s3._sweep_s3() is True
    assert seen == [mode]


def test_register_enqueues_with_the_mode(monkeypatch):
    calls = []
    monkeypatch.setattr(intake_s3.queue, "enqueue", lambda conn, doc_id, parse_mode="nightly": calls.append(parse_mode))

    class Conn:
        def execute(self, sql, params=None):
            class R:
                def fetchone(self):
                    return None if "content_hash = %s" in sql else ("doc-id",)
            return R()
    monkeypatch.setattr(intake_s3, "get_settings", lambda: Settings())
    assert intake_s3._register(Conn(), "a.pdf", b"%PDF", parse_mode="immediate") == "new"
    assert calls == ["immediate"]
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_intake_parse_mode.py -v`
Expected: FAIL (`_register() got an unexpected keyword argument 'parse_mode'`).

- [ ] **Step 3: Implement.** In `worker/intake_s3.py`:

  1. `def _register(conn, filename: str, content: bytes, parse_mode: str = "nightly") -> str:`, and change `queue.enqueue(conn, doc_id)` to `queue.enqueue(conn, doc_id, parse_mode=parse_mode)`.
  2. In `_sweep_s3`, replace `content = s3.get_object(Bucket=bucket, Key=key)["Body"].read()` and the `_register` call with:

```python
            obj = s3.get_object(Bucket=bucket, Key=key)
            content = obj["Body"].read()
            # The admin upload's "Parse now" box (x-amz-meta-parse-mode). Anything
            # else, including a missing header, is the nightly default.
            mode = "immediate" if (obj.get("Metadata") or {}).get("parse-mode") == "immediate" else "nightly"
            with get_pool().connection() as conn:
                if _register(conn, filename, content, parse_mode=mode) == "new":
```

  (The body of that `if` is unchanged.)
  3. Add a sentence to the module docstring: "An intake object's `parse-mode: immediate` metadata (set by the admin upload) makes its job parse in real time; otherwise it waits for the nightly batch."

- [ ] **Step 4: Run to verify they pass**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_intake_parse_mode.py tests/test_intake_prefix_per_env.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/worker/intake_s3.py search-service/tests/test_intake_parse_mode.py
git commit -m "feat(intake): parse-mode object metadata chooses real time or the nightly batch"
```

### Task D9: `batch_parse load` does not wait on jobs that wait for the batch

**Files:**
- Modify: `search-service/scripts/batch_parse.py`
- Test: `search-service/tests/test_batch_parse_script.py`

- [ ] **Step 1: Write the failing test** (append to `tests/test_batch_parse_script.py`):

```python
def test_wait_for_open_jobs_ignores_jobs_waiting_for_the_nightly_batch(monkeypatch):
    import contextlib
    from scripts import batch_parse
    sql_seen = []

    class Conn:
        def execute(self, sql, params=None):
            sql_seen.append(sql)

            class R:
                def fetchone(self):
                    return (0,)
            return R()

    import app.db
    monkeypatch.setattr(app.db, "get_pool",
                        lambda: type("P", (), {"connection": lambda self: contextlib.nullcontext(Conn())})())
    batch_parse._wait_for_open_jobs(["d1"], "group 1")
    assert "NOT awaiting_batch" in sql_seen[0]
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_batch_parse_script.py -v -k awaiting`
Expected: FAIL (the assertion).

- [ ] **Step 3: Implement.** In `_wait_for_open_jobs`, change the SQL's `AND status IN ('queued','running')` to `AND status IN ('queued','running') AND NOT awaiting_batch`, and extend the docstring: "Jobs parked for the nightly batch are not waited on: `load` writes text the parse stage re-uses, so its own jobs never park, and an unrelated parked job would otherwise block the load until morning."

- [ ] **Step 4: Run to verify it passes**

Run: `cd search-service && ./venv/bin/python -m pytest tests/test_batch_parse_script.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add search-service/scripts/batch_parse.py search-service/tests/test_batch_parse_script.py
git commit -m "fix(batch_parse): load does not wait on jobs parked for the nightly batch"
```

**Checkpoint (Part D done):** with `PARSE_BATCH_ENABLED=true`, a nightly job splits, parks, goes out at midnight Eastern, comes back as `returned` pages, and is finished by the ladder on the next claim. Turning the switch off sends every parked job without a page in flight to real time.

---

# Part E — App tier: upload option, Re-ingest now, status

Jest DB suites (`*.db.test.ts`) need `DATABASE_URL` and the migrated local database (`npm run migration:run` after Task A3). A skipped `describe` is not a pass.

### Task E1: Intake route: "Parse now" becomes S3 object metadata

**Files:**
- Create: `src/lib/intake.ts`
- Modify: `src/app/api/admin/intake/route.ts`
- Test: `src/__tests__/admin-intake-parse-mode.test.ts` (new)

- [ ] **Step 1: Write the failing test** `src/__tests__/admin-intake-parse-mode.test.ts`:

```ts
/** @jest-environment node */
import { NextRequest } from 'next/server'
import { PutObjectCommand } from '@aws-sdk/client-s3'
import { POST as intakeRoute } from '@/app/api/admin/intake/route'
import { intakePutInput } from '@/lib/intake'

jest.mock('@aws-sdk/client-s3', () => ({
  S3Client: jest.fn().mockImplementation(() => ({ send: jest.fn().mockResolvedValue({}) })),
  PutObjectCommand: jest.fn().mockImplementation((input: unknown) => ({ input })),
}))
jest.mock('@/db/data-source', () => ({ initializeDatabase: jest.fn() }))
jest.mock('@/db/queries/audit', () => ({ writeAudit: jest.fn() }))

beforeAll(() => {
  process.env.ADMIN_API_TOKEN = 'test-admin-token'
  process.env.DOCUMENTS_S3_BUCKET = 'test-bucket'
  delete process.env.INTAKE_LOCAL_DIR
})

beforeEach(() => (PutObjectCommand as unknown as jest.Mock).mockClear())

function req(parseMode?: string) {
  const form = new FormData()
  form.append('files', new File(['%PDF-1.7 tiny'], 'a.pdf', { type: 'application/pdf' }))
  if (parseMode) form.append('parseMode', parseMode)
  return new NextRequest('http://localhost/api/admin/intake', {
    method: 'POST',
    body: form,
    headers: { authorization: 'Bearer test-admin-token' },
  })
}

function putInput() {
  return (PutObjectCommand as unknown as jest.Mock).mock.calls[0][0]
}

describe('intake parse mode', () => {
  it('tags the intake object when Parse now is chosen', async () => {
    const res = await intakeRoute(req('immediate'))
    expect(res.status).toBe(200)
    expect(putInput().Metadata).toEqual({ 'parse-mode': 'immediate' })
  })

  it('sends no metadata by default (the worker treats that as nightly)', async () => {
    await intakeRoute(req())
    expect(putInput().Metadata).toBeUndefined()
  })

  it('ignores any other value', async () => {
    await intakeRoute(req('tonight-please'))
    expect(putInput().Metadata).toBeUndefined()
  })

  it('builds the PutObject input', () => {
    const body = new Uint8Array([1])
    expect(intakePutInput('b', 'intake/a.pdf', body, false)).toEqual({ Bucket: 'b', Key: 'intake/a.pdf', Body: body })
  })
})
```

- [ ] **Step 2: Run to verify it fails**

Run: `npx jest src/__tests__/admin-intake-parse-mode.test.ts`
Expected: FAIL with `Cannot find module '@/lib/intake'`.

- [ ] **Step 3: Implement.** Create `src/lib/intake.ts`:

```ts
/**
 * PutObject input for one admin upload into the intake prefix.
 *
 * `immediate` adds the object metadata `parse-mode: immediate` (sent as the
 * x-amz-meta-parse-mode header). The worker's intake sweep reads it and
 * parses the document at once (search-service/worker/intake_s3.py). Without
 * it the document waits for the nightly parse batch (midnight US Eastern).
 */
export function intakePutInput(
  bucket: string,
  key: string,
  body: Uint8Array,
  immediate: boolean,
) {
  return {
    Bucket: bucket,
    Key: key,
    Body: body,
    ...(immediate ? { Metadata: { 'parse-mode': 'immediate' } } : {}),
  }
}
```

In `src/app/api/admin/intake/route.ts`:
  1. Add `import { intakePutInput } from '../../../../lib/intake'`.
  2. After `const files = form…` add `const immediate = form.get('parseMode') === 'immediate'`.
  3. Replace the `new PutObjectCommand({ Bucket: bucket, Key: \`${intakePrefix}${name}\`, Body: bytes })` argument with `intakePutInput(bucket, \`${intakePrefix}${name}\`, bytes, immediate)`.
  4. In both `writeAudit` calls, add `parseMode: immediate ? 'immediate' : 'nightly'` to `after`.
  5. Add one line to the comment block at the top: "A local INTAKE_LOCAL_DIR drop cannot carry the parse mode; it is always nightly (and nightly is real time while PARSE_BATCH_ENABLED is off, as it is locally by default)."

- [ ] **Step 4: Run to verify it passes**

Run: `npx jest src/__tests__/admin-intake-parse-mode.test.ts src/__tests__/admin-intake.test.ts`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/intake.ts src/app/api/admin/intake/route.ts src/__tests__/admin-intake-parse-mode.test.ts
git commit -m "feat(intake): Parse now is carried to the worker as S3 object metadata"
```

### Task E2: "Re-ingest now"

**Files:**
- Modify: `src/db/queries/documentsAdmin.ts` (`reenqueueIngestion`)
- Modify: `src/app/api/admin/documents/[id]/reingest/route.ts`
- Test: `src/__tests__/admin-documents.db.test.ts`

- [ ] **Step 1: Write the failing tests.** In `src/__tests__/admin-documents.db.test.ts`, add after the test `'re-enqueues ingestion once, then refuses while the job is open'`:

```ts
  it('Re-ingest now switches an open nightly job to immediate and clears the wait', async () => {
    await reenqueueIngestion(docId, identity) // ensure an open job (error if one exists: fine)
    await AppDataSource.query(
      `UPDATE ingestion_jobs SET awaiting_batch = true
       WHERE document_id = $1 AND status IN ('queued', 'running')`,
      [docId],
    )
    const result = await reenqueueIngestion(docId, identity, { immediate: true })
    expect(result).toMatchObject({ switched: true })
    const [job] = await AppDataSource.query(
      `SELECT parse_mode AS "parseMode", awaiting_batch AS "awaitingBatch" FROM ingestion_jobs
       WHERE document_id = $1 AND status IN ('queued', 'running')`,
      [docId],
    )
    expect(job).toEqual({ parseMode: 'immediate', awaitingBatch: false })
  })

  it('a new job records the parse mode it was asked for', async () => {
    const close = () =>
      AppDataSource.query(
        `UPDATE ingestion_jobs SET status = 'done' WHERE document_id = $1 AND status IN ('queued', 'running')`,
        [docId],
      )
    const mode = async () =>
      (
        await AppDataSource.query(
          `SELECT parse_mode AS "parseMode" FROM ingestion_jobs
           WHERE document_id = $1 AND status = 'queued'`,
          [docId],
        )
      )[0].parseMode
    await close()
    await reenqueueIngestion(docId, identity)
    expect(await mode()).toBe('nightly')
    await close()
    await reenqueueIngestion(docId, identity, { immediate: true })
    expect(await mode()).toBe('immediate')
  })
```

- [ ] **Step 2: Run to verify they fail**

Run: `npx jest src/__tests__/admin-documents.db.test.ts -t "parse mode|Re-ingest now"`
Expected: FAIL (`switched` missing; `parse_mode` stays nightly).

- [ ] **Step 3: Implement.** Replace `reenqueueIngestion` in `src/db/queries/documentsAdmin.ts`:

```ts
/**
 * Re-enqueue ingestion for a document.
 *
 * Default: a nightly job (parsed in the midnight-Eastern batch); refused while
 * an open job exists. `immediate`: a job that parses at once at full price; on
 * an open job it switches that job to immediate and clears awaiting_batch
 * instead of refusing (spec 7). The worker never re-sends a page that is
 * already in a batch; such a job still waits for that batch's reply.
 */
export async function reenqueueIngestion(
  id: string,
  identity: AdminIdentity,
  opts: { immediate?: boolean } = {},
): Promise<{ jobId: string; switched?: boolean } | { error: string } | null> {
  const doc = await AppDataSource.getRepository(Document).findOne({
    where: { id },
  })
  if (!doc) return null
  const parseMode = opts.immediate ? 'immediate' : 'nightly'
  // The partial unique index ingestion_jobs_one_open_per_doc is the arbiter:
  // ON CONFLICT (document_id) WHERE <index predicate> infers it, making the
  // open-job check and the insert one atomic statement (no enqueue race).
  const [job] = await AppDataSource.query(
    `INSERT INTO ingestion_jobs (document_id, status, parse_mode) VALUES ($1, 'queued', $2)
     ON CONFLICT (document_id) WHERE status IN ('queued', 'running') DO NOTHING
     RETURNING id`,
    [id, parseMode],
  )
  if (job) {
    await writeAudit({
      ...auditActor(identity),
      action: 'create',
      entityType: 'ingestion_job',
      entityId: job.id,
      after: { documentId: id, status: 'queued', parseMode },
    })
    return { jobId: job.id }
  }
  if (!opts.immediate) return { error: 'an open ingestion job already exists' }
  // A CTE so the driver returns plain rows for this UPDATE … RETURNING.
  const [open] = await AppDataSource.query(
    `WITH u AS (
       UPDATE ingestion_jobs SET parse_mode = 'immediate', awaiting_batch = false, updated_at = now()
       WHERE document_id = $1 AND status IN ('queued', 'running')
       RETURNING id
     ) SELECT id FROM u`,
    [id],
  )
  if (!open) return { error: 'the open job just finished; try again' }
  await writeAudit({
    ...auditActor(identity),
    action: 'update',
    entityType: 'ingestion_job',
    entityId: open.id,
    after: { documentId: id, parseMode: 'immediate', awaitingBatch: false },
  })
  return { jobId: open.id, switched: true }
}
```

Check that `'update'` is an allowed `action` for `writeAudit`: `grep -n "action" src/db/queries/audit.ts`. If the type is a union without `'update'`, use whichever member the file uses for edits (e.g. `'edit'`). Do not widen the union.

In `src/app/api/admin/documents/[id]/reingest/route.ts`, after the `isUuid` check:

```ts
    // Body is optional: the review bar and bulk re-ingest POST nothing (nightly).
    const body = await req.json().catch(() => ({}))
    const immediate = body?.immediate === true
```

then call `reenqueueIngestion(id, identity!, { immediate })` and return `NextResponse.json({ ok: true, jobId: result.jobId, switched: result.switched ?? false })`.

- [ ] **Step 4: Run to verify they pass**

Run: `npx jest src/__tests__/admin-documents.db.test.ts`
Expected: all PASS, including the existing "refuses while the job is open" test (default mode keeps that message).

- [ ] **Step 5: Commit**

```bash
git add src/db/queries/documentsAdmin.ts "src/app/api/admin/documents/[id]/reingest/route.ts" src/__tests__/admin-documents.db.test.ts
git commit -m "feat(admin): Re-ingest now parses at once, switching an open nightly job"
```

### Task E3: Worker health counts parked jobs apart

**Files:**
- Modify: `src/db/queries/workerHealth.ts`
- Modify: `src/__tests__/worker-health.db.test.ts`

- [ ] **Step 1: Write the failing test.** In `src/__tests__/worker-health.db.test.ts`, import `deriveStatus` alongside `getWorkerHealth`, and replace the test `'determines pending vs stale from intake file age (pure logic)'` (which re-implements the logic) with:

```ts
  it('derives the status from the real function', () => {
    const h = (queueDepth: number, waitingForBatch: number, intakeBacklog: number, oldestAgeSeconds: number) =>
      deriveStatus({ queueDepth, waitingForBatch, intakeBacklog, oldestAgeSeconds }, 20)
    expect(h(1, 0, 0, 0)).toBe('processing')
    expect(h(0, 0, 1, 5)).toBe('pending') // young file
    expect(h(0, 0, 1, 25)).toBe('stale') // old file
    expect(h(0, 3, 0, 0)).toBe('waiting') // parked for the nightly batch
    expect(h(0, 3, 1, 25)).toBe('stale') // a stuck intake still alarms
    expect(h(1, 3, 0, 0)).toBe('processing')
    expect(h(0, 0, 0, 0)).toBe('idle')
  })

  it('reports jobs waiting for the nightly batch separately', async () => {
    const health = await getWorkerHealth()
    expect(typeof health.waitingForBatch).toBe('number')
  })
```

- [ ] **Step 2: Run to verify it fails**

Run: `npx jest src/__tests__/worker-health.db.test.ts`
Expected: FAIL (`deriveStatus` is not exported).

- [ ] **Step 3: Implement.** In `src/db/queries/workerHealth.ts`:

  1. The interface:

```ts
export interface WorkerHealth {
  /** Open jobs the worker can run now: queued + running, not parked for the nightly batch. */
  queueDepth: number
  /** Jobs parked until the nightly parse batch returns (awaiting_batch). */
  waitingForBatch: number
  /** Most recent job transition (updated_at across all jobs), ISO string or null. */
  lastProcessedAt: string | null
  /** Files in the S3 intake/ prefix that have no registered documents row yet. */
  intakeBacklog: number
  /** 'idle' | 'processing' | 'pending' | 'stale' | 'waiting' (see deriveStatus). */
  status: 'idle' | 'processing' | 'pending' | 'stale' | 'waiting'
}
```

  2. Add, and document in the function comment above `getWorkerHealth` ("`waiting`: nothing to run now, but jobs are parked for tonight's parse batch"):

```ts
export function deriveStatus(
  h: {
    queueDepth: number
    waitingForBatch: number
    intakeBacklog: number
    oldestAgeSeconds: number
  },
  staleThresholdSeconds: number,
): WorkerHealth['status'] {
  if (h.queueDepth > 0) return 'processing'
  if (h.intakeBacklog > 0)
    return h.oldestAgeSeconds > staleThresholdSeconds ? 'stale' : 'pending'
  if (h.waitingForBatch > 0) return 'waiting'
  return 'idle'
}
```

  3. The query:

```ts
  const [row] = await AppDataSource.query(`
    SELECT
      count(*) FILTER (WHERE status IN ('queued', 'running') AND NOT awaiting_batch)::int AS "queueDepth",
      count(*) FILTER (WHERE status = 'queued' AND awaiting_batch)::int AS "waitingForBatch",
      max(updated_at) AS "lastProcessedAt"
    FROM ingestion_jobs
  `)
  const queueDepth: number = row?.queueDepth ?? 0
  const waitingForBatch: number = row?.waitingForBatch ?? 0
```

  4. Replace the `let status … if/else` block with `const status = deriveStatus({ queueDepth, waitingForBatch, intakeBacklog: count, oldestAgeSeconds }, staleThresholdSeconds)`, and return `{ queueDepth, waitingForBatch, lastProcessedAt, intakeBacklog: count, status }`.

  5. `src/app/admin/upload/page.tsx` declares its own `WorkerHealth` interface and a `STATUS_STYLES` record keyed by status. Add `waitingForBatch: number` and `'waiting'` to that interface, and add this entry to `STATUS_STYLES` (Task E5 tests it):

```ts
  waiting: {
    color: '#555',
    label: 'waiting for the nightly parse batch (midnight US Eastern)',
  },
```

- [ ] **Step 4: Run to verify it passes**

Run: `npx jest src/__tests__/worker-health.db.test.ts src/__tests__/worker-health-route.db.test.ts src/__tests__/corpus-health.db.test.ts`
Expected: all PASS. Then `npx tsc --noEmit` exits 0, which also catches the upload page's record.

- [ ] **Step 5: Commit**

```bash
git add src/db/queries/workerHealth.ts src/__tests__/worker-health.db.test.ts src/app/admin/upload/page.tsx
git commit -m "feat(health): jobs parked for the nightly batch are 'waiting', not queue depth"
```

### Task E4: Parse state in the document detail, and its wording

**Files:**
- Create: `src/lib/parseStatus.ts`
- Modify: `src/db/queries/documentsAdmin.ts` (`AdminDocumentDetail`, `getAdminDocumentDetail`)
- Test: `src/__tests__/parse-status.test.ts` (new), `src/__tests__/admin-documents.db.test.ts`

- [ ] **Step 1: Write the failing tests.** `src/__tests__/parse-status.test.ts`:

```ts
import {
  NIGHTLY_NOTE,
  parseNotesSummary,
  parseStatusLine,
} from '@/lib/parseStatus'

const job = (over: Record<string, unknown> = {}) => ({
  status: 'queued',
  parseMode: 'nightly',
  awaitingBatch: true,
  ...over,
})

describe('parseStatusLine', () => {
  it('says the document waits for tonight', () => {
    expect(parseStatusLine({ job: job(), pendingPages: 12, submittedPages: 0 })).toBe(
      "Waiting for tonight's parse batch (12 pages), sent at midnight US Eastern.",
    )
  })
  it('says the pages are in the batch', () => {
    expect(parseStatusLine({ job: job(), pendingPages: 0, submittedPages: 40 })).toBe(
      "In tonight's parse batch (40 pages); expected by morning.",
    )
  })
  it('says nothing when the job is not parked', () => {
    expect(parseStatusLine({ job: job({ awaitingBatch: false }), pendingPages: 3, submittedPages: 0 })).toBeNull()
    expect(parseStatusLine({ job: job({ status: 'done' }), pendingPages: 0, submittedPages: 0 })).toBeNull()
    expect(parseStatusLine({ job: null, pendingPages: 0, submittedPages: 0 })).toBeNull()
  })
})

describe('parseNotesSummary', () => {
  it('names the pages per path', () => {
    expect(parseNotesSummary({ image: [12], split: [263, 264], fallback: [43], low_quality: [88] })).toBe(
      'sent as an image: page 12; split in two: pages 263, 264; text-layer fallback: page 43; low numbers-kept score: page 88',
    )
  })
  it.each([[null], ['x'], [[1, 2]], [{ image: 'p12' }], [{ image: [1.5] }], [{}], [{ image: [] }]])(
    'treats %p as no notes',
    (notes) => {
      expect(parseNotesSummary(notes)).toBeNull()
    },
  )
})

it('keeps the agreed nightly wording', () => {
  expect(NIGHTLY_NOTE).toBe(
    'New documents are parsed in the nightly batch (midnight US Eastern) at half the cost. Please check back in the morning. Use Parse now only if you need the document today.',
  )
})
```

In `src/__tests__/admin-documents.db.test.ts`, extend `'returns detail for an existing document'` with:

```ts
    expect(detail?.parse).toEqual({ pendingPages: 0, submittedPages: 0, notes: null })
```

- [ ] **Step 2: Run to verify they fail**

Run: `npx jest src/__tests__/parse-status.test.ts`
Expected: FAIL with `Cannot find module '@/lib/parseStatus'`.

- [ ] **Step 3: Implement.** Create `src/lib/parseStatus.ts`:

```ts
/**
 * Wording for the nightly parse batch (docs/superpowers/specs/
 * 2026-12-10-large-doc-nightly-batch-parse-design.md, section 7).
 */
export const NIGHTLY_NOTE =
  'New documents are parsed in the nightly batch (midnight US Eastern) at half the cost. Please check back in the morning. Use Parse now only if you need the document today.'

export interface ParseState {
  job: { status: string; parseMode?: string; awaitingBatch?: boolean } | null
  pendingPages: number
  submittedPages: number
}

export function parseStatusLine(s: ParseState): string | null {
  if (!s.job || !['queued', 'running'].includes(s.job.status) || !s.job.awaitingBatch)
    return null
  if (s.submittedPages > 0)
    return `In tonight's parse batch (${s.submittedPages} pages); expected by morning.`
  return `Waiting for tonight's parse batch (${s.pendingPages} pages), sent at midnight US Eastern.`
}

const NOTE_LABELS: [string, string, string][] = [
  ['image', 'sent as an image', 'sent as images'],
  ['split', 'split in two', 'split in two'],
  ['fallback', 'text-layer fallback', 'text-layer fallback'],
  ['low_quality', 'low numbers-kept score', 'low numbers-kept score'],
]

/** document_texts.parse_notes as one line; anything malformed means no notes. */
export function parseNotesSummary(notes: unknown): string | null {
  if (!notes || typeof notes !== 'object' || Array.isArray(notes)) return null
  const parts: string[] = []
  for (const [key, one, many] of NOTE_LABELS) {
    const pages = (notes as Record<string, unknown>)[key]
    if (!Array.isArray(pages) || pages.length === 0) continue
    if (!pages.every((p) => Number.isInteger(p))) return null
    parts.push(
      pages.length === 1
        ? `${one}: page ${pages[0]}`
        : `${many}: pages ${pages.join(', ')}`,
    )
  }
  return parts.length > 0 ? parts.join('; ') : null
}
```

In `src/db/queries/documentsAdmin.ts`:
  1. `AdminDocumentDetail.latestJob` gains `parseMode: string` and `awaitingBatch: boolean`. Add the field `parse: { pendingPages: number; submittedPages: number; notes: unknown }`.
  2. In `getAdminDocumentDetail`, the jobs query selects `status, stage, error, attempts, parse_mode AS "parseMode", awaiting_batch AS "awaitingBatch"`. Add:

```ts
  const [pageCounts] = await AppDataSource.query(
    `SELECT count(*) FILTER (WHERE p.status = 'pending')::int AS "pendingPages",
            count(*) FILTER (WHERE p.status = 'submitted')::int AS "submittedPages"
     FROM parse_pages p JOIN documents d ON d.id = p.document_id
     WHERE p.document_id = $1
       AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)`,
    [id],
  )
  const [texts] = await AppDataSource.query(
    `SELECT parse_notes AS "parseNotes" FROM document_texts WHERE document_id = $1`,
    [id],
  )
```

  and add to the returned object:

```ts
    parse: {
      pendingPages: pageCounts?.pendingPages ?? 0,
      submittedPages: pageCounts?.submittedPages ?? 0,
      notes: texts?.parseNotes ?? null,
    },
```

- [ ] **Step 4: Run to verify they pass**

Run: `npx jest src/__tests__/parse-status.test.ts src/__tests__/admin-documents.db.test.ts`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/parseStatus.ts src/db/queries/documentsAdmin.ts src/__tests__/parse-status.test.ts src/__tests__/admin-documents.db.test.ts
git commit -m "feat(admin): document detail carries parse state; nightly wording in one place"
```

### Task E5: The upload checkbox, the document buttons, the status lines

**Files:**
- Modify: `src/app/admin/upload/page.tsx`
- Modify: `src/app/admin/documents/[id]/page.tsx`
- Test: `src/__tests__/admin-upload-page.test.tsx`, `src/__tests__/admin-editor.test.tsx`

- [ ] **Step 1: Write the failing tests.** Append to `src/__tests__/admin-upload-page.test.tsx`:

```tsx
describe('UploadPage — nightly parse', () => {
  function uploadMock(health = healthOk) {
    return jest.fn((url: string, init?: any) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(health)
      if (url === '/api/admin/intake') {
        const file = (init.body as FormData).get('files') as File
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [file.name] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [], total: 0 }),
      })
    })
  }

  it('explains the nightly default and sends parseMode only when Parse now is ticked', async () => {
    const fetchMock = uploadMock()
    global.fetch = fetchMock as any
    renderPage()
    expect(
      screen.getByText(/parsed in the nightly batch \(midnight US Eastern\) at half the cost/),
    ).toBeInTheDocument()
    const zone = screen.getByLabelText('Drop PDFs here or click to choose files')
    await act(async () => {
      fireEvent.drop(zone, { dataTransfer: { files: [pdf('a.pdf')] } })
    })
    fireEvent.click(screen.getByLabelText('Parse now (full price)'))
    await act(async () => {
      fireEvent.drop(zone, { dataTransfer: { files: [pdf('b.pdf')] } })
    })
    const posts = fetchMock.mock.calls.filter((c) => c[0] === '/api/admin/intake')
    expect((posts[0][1].body as FormData).get('parseMode')).toBeNull()
    expect((posts[1][1].body as FormData).get('parseMode')).toBe('immediate')
  })

  it('shows jobs waiting for the nightly batch', async () => {
    const waiting = {
      ok: true,
      json: () =>
        Promise.resolve({
          ok: true,
          health: { queueDepth: 0, waitingForBatch: 4, lastProcessedAt: null, intakeBacklog: 0, status: 'waiting' },
        }),
    }
    global.fetch = uploadMock(waiting as any) as any
    renderPage()
    expect(
      await screen.findByText(/waiting for the nightly parse batch \(midnight US Eastern\)/),
    ).toBeInTheDocument()
    expect(screen.getByText(/Waiting for tonight's batch: 4/)).toBeInTheDocument()
  })
})
```

In `src/__tests__/admin-editor.test.tsx`:
  1. Extend `setupFetchMock`'s `opts` type with `detailExtra?: Record<string, any>`, and add `...(opts.detailExtra ?? {}),` as the last spread in `const detail = {…}`.
  2. Add inside `describe('DocumentEditorPage', …)`:

```tsx
  it('Re-ingest leaves parsing to the nightly batch; Re-ingest now asks for it at once', async () => {
    const fetchMock = setupFetchMock()
    render(
      <ChakraProvider>
        <DocumentEditorPage />
      </ChakraProvider>,
    )
    const reingests = () =>
      fetchMock.mock.calls.filter(
        (c: any[]) => c[0] === '/api/admin/documents/test-doc-id-123/reingest',
      )
    fireEvent.click(await screen.findByText('Re-ingest now'))
    await waitFor(() => expect(reingests()).toHaveLength(1))
    expect(JSON.parse(reingests()[0][1].body)).toEqual({ immediate: true })
    await waitFor(() => expect(screen.getByText('Re-ingest')).not.toBeDisabled())
    fireEvent.click(screen.getByText('Re-ingest'))
    await waitFor(() => expect(reingests()).toHaveLength(2))
    expect(JSON.parse(reingests()[1][1].body)).toEqual({ immediate: false })
    expect(
      await screen.findByText(/parsed in the nightly batch \(midnight US Eastern\)/),
    ).toBeInTheDocument()
  })

  it('shows the parse status and the parse notes', async () => {
    setupFetchMock(undefined, [], undefined, {
      detailExtra: {
        latestJob: {
          status: 'queued',
          stage: null,
          error: null,
          attempts: 0,
          parseMode: 'nightly',
          awaitingBatch: true,
        },
        parse: { pendingPages: 12, submittedPages: 0, notes: { fallback: [43] } },
      },
    })
    render(
      <ChakraProvider>
        <DocumentEditorPage />
      </ChakraProvider>,
    )
    expect(
      await screen.findByText(
        "Waiting for tonight's parse batch (12 pages), sent at midnight US Eastern.",
      ),
    ).toBeInTheDocument()
    expect(screen.getByText('text-layer fallback: page 43')).toBeInTheDocument()
  })
```

- [ ] **Step 2: Run to verify they fail**

Run: `npx jest src/__tests__/admin-upload-page.test.tsx src/__tests__/admin-editor.test.tsx`
Expected: the four new tests FAIL (no checkbox, no "Re-ingest now", no status rows).

- [ ] **Step 3: Implement the upload page** (`src/app/admin/upload/page.tsx`):
  1. `import { NIGHTLY_NOTE } from '../../../lib/parseStatus'`.
  2. State: `const [parseNow, setParseNow] = useState(false)`.
  3. In `uploadFiles`, after `form.append('files', f)`: `if (parseNow) form.append('parseMode', 'immediate')`. Change the hook's dependency list from `[loadHealth]` to `[loadHealth, parseNow]`.
  4. In the health panel's numbers line, after the queue-depth number, insert (one text node, so the test can match it):

```tsx
            <span>{`Waiting for tonight's batch: ${health.waitingForBatch ?? 0}`}</span>{' '}
            ·{' '}
```

  5. Directly above the dropzone `<div role='button' …>`, add:

```tsx
      <label
        style={{ display: 'flex', gap: 8, alignItems: 'center', marginBottom: 4 }}
      >
        <input
          type='checkbox'
          checked={parseNow}
          onChange={(e) => setParseNow(e.target.checked)}
          disabled={busy}
        />
        Parse now (full price)
      </label>
      <Text style={{ fontSize: 13, color: '#666', marginBottom: 12 }}>
        {NIGHTLY_NOTE}
      </Text>
```

- [ ] **Step 4: Implement the document page** (`src/app/admin/documents/[id]/page.tsx`):
  1. `import { NIGHTLY_NOTE, parseNotesSummary, parseStatusLine } from '../../../../lib/parseStatus'`.
  2. In the `Detail` type, `latestJob` gains `parseMode?: string; awaitingBatch?: boolean`. Add `parse?: { pendingPages: number; submittedPages: number; notes: unknown }`.
  3. Replace `reingest`:

```tsx
  const reingest = async (immediate: boolean) => {
    setBusy(true)
    try {
      setError(null)
      setNotice(null)
      if (!(await flushPendingEdits(id))) {
        setError('Fix invalid fields or retry failed saves before re-ingesting.')
        return
      }
      await adminFetch(`/api/admin/documents/${id}/reingest`, {
        method: 'POST',
        body: JSON.stringify({ immediate }),
      })
      setNotice(
        immediate
          ? 'Re-queued: parsing now at full price.'
          : `Re-queued. ${NIGHTLY_NOTE}`,
      )
      await load()
    } catch (err: any) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }
```

  4. Right after the closing `)}` of the `{detail?.latestJob && (…)}` block, still inside `<tbody>`:

```tsx
                  {(() => {
                    const line = detail
                      ? parseStatusLine({
                          job: detail.latestJob,
                          pendingPages: detail.parse?.pendingPages ?? 0,
                          submittedPages: detail.parse?.submittedPages ?? 0,
                        })
                      : null
                    const notes = parseNotesSummary(detail?.parse?.notes)
                    return (
                      <>
                        {line && (
                          <tr>
                            <td style={{ ...cell, fontWeight: 500 }}>Parse</td>
                            <td style={cell}>{line}</td>
                          </tr>
                        )}
                        {notes && (
                          <tr>
                            <td style={{ ...cell, fontWeight: 500 }}>Parse notes</td>
                            <td style={cell}>{notes}</td>
                          </tr>
                        )}
                      </>
                    )
                  })()}
```

  5. Replace the single Re-ingest button with:

```tsx
              <button
                onClick={() => reingest(false)}
                disabled={busy}
                title='Re-run the ingestion pipeline on the same PDF. A changed PDF is parsed in tonight’s batch (midnight US Eastern, half price); an unchanged one re-uses its stored text at once. AI summaries and AI-extracted metadata are regenerated; fields and summaries edited by a person are preserved.'
                className='admin-btn'
                style={actionButton}
              >
                Re-ingest
              </button>
              <button
                onClick={() => reingest(true)}
                disabled={busy}
                title='Re-run the pipeline and parse now at full price. Prefer Re-ingest unless you need the document today.'
                className='admin-btn'
                style={actionButton}
              >
                Re-ingest now
              </button>
```

- [ ] **Step 5: Run to verify they pass**

Run: `npx jest src/__tests__/admin-upload-page.test.tsx src/__tests__/admin-editor.test.tsx src/__tests__/admin-review-page.test.tsx`
Expected: all PASS. The editor test `'Re-ingest from the bar POSTs /reingest…'` still passes: the review bar's button calls the route with no body, which is nightly.

Then run: `npm run lint`, `npm run format:check` and `npx tsc --noEmit`. Expected: clean. Fix formatting with `npx prettier --write <the changed files>` if `format:check` complains.

- [ ] **Step 6: Commit**

```bash
git add src/app/admin/upload/page.tsx "src/app/admin/documents/[id]/page.tsx" src/__tests__/admin-upload-page.test.tsx src/__tests__/admin-editor.test.tsx
git commit -m "feat(admin): Parse now on upload, Re-ingest now, nightly note and parse status"
```

### Task E6: The admin guide

**Files:**
- Modify: `src/app/admin/guide/page.tsx`
- Test: `src/__tests__/admin-guide-page.test.tsx`

- [ ] **Step 1: Write the failing test** (add to the existing `describe`):

```tsx
  it('explains the nightly parse batch', () => {
    render(<GuidePage />)
    expect(screen.getAllByText(/nightly batch/i).length).toBeGreaterThan(0)
    expect(screen.getByText(/Re-ingest now/)).toBeInTheDocument()
  })
```

Use the render call and component name the file's existing tests use (read its first 10 lines).

- [ ] **Step 2: Run to verify it fails**

Run: `npx jest src/__tests__/admin-guide-page.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement.** In `src/app/admin/guide/page.tsx`:
  1. At the end of the "Typical workflow" paragraph (after "…to make it publicly searchable."), add: " New uploads are parsed in the nightly batch at midnight US Eastern, at half the cost, so check back in the morning. Tick Parse now (full price) on the Upload page only when you need the document today."
  2. In the re-ingest paragraph (starting "Re-ingesting a document runs it through this pipeline again."), add after its first sentence: " Re-ingest waits for the nightly batch when the PDF has changed. An unchanged PDF re-uses its stored text and runs at once. Re-ingest now parses at once at full price. On a document already waiting for tonight's batch, it moves the document to the front."
  3. In the FAQ answer "Uploads are capped at 100MB…", replace "files too large for the OCR service are downsampled automatically before processing" with "a page too large for the parser is sent as an image instead".
  4. Add one FAQ entry after "I uploaded a file and it never appeared.":

```tsx
    <p style={{ marginBottom: 4 }}>
      <strong>My upload is registered but still has no text.</strong>
    </p>
    <p style={{ marginBottom: 12 }}>
      It is waiting for the nightly batch, which is sent at midnight US Eastern
      and usually returns by morning. The document page shows &ldquo;Waiting
      for tonight&rsquo;s parse batch&rdquo; while it waits. Use Re-ingest now
      on that page if you need it today.
    </p>
```

- [ ] **Step 4: Run to verify it passes**

Run: `npx jest src/__tests__/admin-guide-page.test.tsx`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/app/admin/guide/page.tsx src/__tests__/admin-guide-page.test.tsx
git commit -m "docs(guide): nightly parse batch, Parse now and Re-ingest now"
```

---

# Part F — Documentation, the parity gate, rollout

### Task F1: Repository docs and the runbook

**Files:**
- Modify: `CLAUDE.md`, `docs/document-management.md`, `.env.example`, `docs/runbooks/pdf-parser-migration.md`

- [ ] **Step 1: `CLAUDE.md`**
  1. In the Write-ownership paragraph, change "The Python side (search-service / ingestion worker) owns `document_chunks`, `document_texts`," to "The Python side (search-service / ingestion worker) owns `document_chunks`, `document_texts`, `parse_pages` and `parse_batches` (the page store and nightly batch),".
  2. Add after the sentence "…and `audit_log`." in the same paragraph: "The app tier may set `ingestion_jobs.parse_mode` and clear `awaiting_batch` (Re-ingest now); only the worker's `queue.defer` sets `awaiting_batch`."
  3. In "Env vars", after the `PARSE_BACKEND` sentence, add: "Nightly parse batch: `PARSE_BATCH_ENABLED` (`false` default: every job parses in real time; it is also the kill switch), `PARSE_BATCH_FILE_TRANSPORT` (`url`|`inline`), `PARSE_BATCH_MAX_PAGES`; the rest are in `app/config.py`. Operations: `docs/runbooks/pdf-parser-migration.md` §16."

- [ ] **Step 2: `.env.example`.** Under the `PARSE_BACKEND` lines, add:

```
# Nightly OpenRouter batch for the sonnet parser (search-service/worker/parsing/batch.py).
# false = every job parses in real time (also the kill switch).
PARSE_BATCH_ENABLED=false
# url = presigned S3 links (needs DOCUMENTS_S3_BUCKET reachable from OpenRouter);
# inline = base64 in the batch (needs OpenRouter to enable it for the account).
PARSE_BATCH_FILE_TRANSPORT=url
PARSE_BATCH_MAX_PAGES=5000
```

  Use whatever transport default Task B2 recorded.

- [ ] **Step 3: `docs/document-management.md`.** Add a section "Page store and nightly parse batch" after the parse-stage section (find it with `grep -n "^## \|^### " docs/document-management.md`):

```markdown
### Page store and nightly parse batch (2026-12)

The sonnet parser works page by page through `parse_pages` (one row per non-blank
page of one source file, keyed by content hash). Real time and the nightly batch
both fill it; a recovery ladder (`worker/parsing/ladder.py`) finishes every page
the same way: PDF → image when a page is over 22MB → a larger budget on `length`
→ top/bottom image halves → the page's own text layer. Outages and credit
errors never fall back; they fail the stage, and finished pages are kept.

Jobs carry `parse_mode` (`nightly` default, `immediate`). A nightly parse with
pages left defers: the job goes back to `queued` with `awaiting_batch=true` and
the claim skips it. At midnight US Eastern the worker submits those pages as an
OpenRouter batch (`parse_batches`); every 10 minutes it collects finished
batches and clears `awaiting_batch` for documents with nothing left in flight.
A batch not back within 30 hours sends its pages to real time.
`PARSE_BATCH_ENABLED=false` makes nightly behave as immediate.

`document_texts.parse_notes` lists pages that took the image, split or fallback
path, or scored low on numbers kept (flag-only; nothing is retried on it).
```

- [ ] **Step 4: Runbook §16.** Append to `docs/runbooks/pdf-parser-migration.md`:

```markdown
## 16. Nightly parse batch: operations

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

Statuses: `submitting` is resolved by reconcile within about 10 minutes.
`abandoned` and `orphaned` sent their pages to real time. `empty` was a quiet
night.

**Re-parse on purpose.** `reingest_all --ids … --reparse` (nightly) or
`--reparse --immediate` (now, full price). `--reparse` deletes the documents'
page rows as well as the stamp.

**URL transport.** OpenRouter fetches page links when the batch runs, up to 24
hours later. Links are presigned for `PARSE_PAGE_URL_TTL_S` (48 hours), but a
link signed with the task role's temporary credentials dies with them. The probe
(`docs/research/2026-12-*-parse-batch-probe.md`) records which signing identity
works. Do not enable `url` transport in an environment until that identity is in
place.
```

  Fill in the probe file's real name, and replace the last paragraph's final two sentences with the probe's actual finding.

- [ ] **Step 5: Commit**

```bash
git add CLAUDE.md .env.example docs/document-management.md docs/runbooks/pdf-parser-migration.md
git commit -m "docs: page store, nightly parse batch, ownership and operations"
```

### Task F2: Parity gate: batch against real time on the reference pages

**Files:**
- Modify: `evaluation/parser-eval/run_adapter.py` (an `openrouter-batch` transport)
- Modify: `evaluation/parser-eval/README.md` (one row)

The gate (spec 9.3) is the p2 transport-parity bar, applied to batch against real time on the frozen reference 8. It also checks that effort is kept, using output tokens. It spends about $0.30.

- [ ] **Step 1: Add the transport.** In `run_adapter.py`:
  1. `ap.add_argument("--transport", choices=["openrouter", "anthropic", "openrouter-batch"], default="openrouter")`.
  2. The key block applies to `openrouter-batch` too: change `if a.transport == "openrouter":` (the key lookup) to `if a.transport in ("openrouter", "openrouter-batch"):`.
  3. Before the final `with ThreadPoolExecutor(4) …` block, add:

```python
def run_batch(idents: list) -> list:
    """All pages as one OpenRouter batch with the worker's own item builder;
    waits for it, then writes each page's text where the scorers read it."""
    import base64

    from worker.parsing import batch as nightly, batch_client, pagefiles
    from worker.parsing.openrouter import FINISH
    from app import config
    config.get_settings.cache_clear()
    # batch_client reads the key through get_settings(): give it this run's key.
    batch_client.get_settings = lambda: settings
    pages, items = {}, []
    for k, ident in enumerate(idents):
        page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
        pages[f"p{k}"] = (ident, page)
        if settings.parse_batch_file_transport == "inline":
            src = {"type": "base64", "media_type": "application/pdf",
                   "data": base64.b64encode(page.pdf).decode()}
        else:
            key = f"{settings.parse_pages_s3_prefix}parity/{k}.pdf"
            pagefiles.put(key, page.pdf)
            src = {"type": "url", "url": pagefiles.url(key)}
        items.append({"custom_id": f"p{k}", "body": policy.batch_message_params(src)})
    created = batch_client.create(settings.parse_batch_route, items)
    print("batch", created["id"], "submitted; polling every 60s", flush=True)
    while (b := batch_client.get(created["id"])).get("status") not in batch_client.TERMINAL:
        time.sleep(60)
    results = {str(it.get("custom_id")): it for it in batch_client.results(created["id"])}
    rows = []
    for cid, (ident, page) in pages.items():
        row = {"id": ident, "transport": a.transport, "policy": policy.POLICY_VERSION,
               "fingerprint": policy.fingerprint()}
        (out / f"{ident}.md").unlink(missing_ok=True)
        message, problem = nightly._body(results.get(cid))
        if message is not None and not nightly._served_ok(message.get("model"), settings):
            message, problem = None, f"served {message.get('model')!r}"
        if message is not None:
            text = policy.normalize(nightly._text(message))
            stop = message.get("stop_reason")
            problem = policy.page_problem(text, FINISH.get(stop, stop), page.layer_chars)
        if problem:
            row.update(status="error", detail=problem)
        else:
            usage = message.get("usage") or {}
            (out / f"{ident}.md").write_text(text)
            row.update(status="ok", chars=len(text), html_table=policy.has_html_table(text),
                       input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
        print(ident, row["status"], row.get("chars"), flush=True)
        rows.append(row)
    print("billed $%.4f" % float((b.get("usage") or {}).get("cost") or 0.0), flush=True)
    return rows
```

  4. Replace the two lines `with ThreadPoolExecutor(4) as pool:` / `rows = list(pool.map(one, idents))` with:

```python
if a.transport == "openrouter-batch":
    rows = run_batch(idents)
else:
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(one, idents))
```

  5. Add `openrouter-batch` to the module docstring's usage line, plus one sentence: "openrouter-batch sends the set as one nightly-style OpenRouter batch with the worker's own builder (worker/parsing/batch.py), so the parity gate measures exactly what the nightly batch stores."

- [ ] **Step 2: README row.** In `evaluation/parser-eval/README.md`'s table, after row 4c, add: `| 4d | run_adapter.py <set_dir> --transport openrouter-batch | The nightly batch path (one OpenRouter batch, the worker's item builder); outputs under <set>/adapter/sonnet-<version>-openrouter-batch/ for the parity gate against the openrouter folder |`

- [ ] **Step 3: Commit the harness** (no spend yet)

```bash
git add evaluation/parser-eval/run_adapter.py evaluation/parser-eval/README.md
git commit -m "feat(eval): openrouter-batch transport for the batch parity gate"
```

- [ ] **Step 4: Run the gate (operator, spends about $0.30, needs the WRI key; ask the user first).** The reference set is `parser-comparison-2026-11-26-v2refs`. Find it with `find evaluation/results -maxdepth 2 -name "*v2refs*"`. Then:
  1. `search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <v2refs_set> --transport openrouter`
  2. `search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <v2refs_set> --transport openrouter-batch` (with url transport: export `DOCUMENTS_S3_BUCKET=askwri-data` and AWS credentials first)
  3. `search-service/venv/bin/python evaluation/parser-eval/score_text_layer.py <v2refs_set> <v2refs_set>/adapter/sonnet-p4-openrouter <v2refs_set>/adapter/sonnet-p4-openrouter-batch`
  4. `search-service/venv/bin/python evaluation/parser-eval/score_v2_method.py <recovery-v2> <out.json> rt=<…>/sonnet-p4-openrouter batch=<…>/sonnet-p4-openrouter-batch`
  5. The median `output_tokens` from each folder's `results.json`: `jq '[.[] | .output_tokens] | sort | .[length/2|floor]' <folder>/results.json`

  **Pass:** cells equal (96 = 96), prose edits ≤ 2 on both, numbers kept within 0.5 pt, median output chars within 15%, median output tokens within 15% (effort kept), 0 error rows. Record the table in `docs/research/2026-12-<dd>-parse-batch-parity.md`, in the shape of `docs/research/2026-12-01-sonnet-policy-gate.md`'s "Transport parity" row.

  **Fail:** do not enable the batch anywhere. Record the failing measure, and tell the user what it is and which setting is suspect: effort dropped silently (output tokens), or a transport difference (chars). Stop.

- [ ] **Step 5: Commit the record**

```bash
git add docs/research/
git commit -m "research(parse): batch vs real-time parity gate on the reference 8"
```

### Task F3: Local-stack validation (operator; real spend, a few dollars)

- [ ] **Step 1:** `./scripts/local-bootstrap.sh`, then run the full suites:
  - `export REQUIRE_DB_TESTS=1`
  - `cd search-service && ./venv/bin/python -m pytest tests/ -q`
  - `npm test`

  Expected: no failures and no DB skips.

- [ ] **Step 2: Configure the local worker.** In `search-service/.env.local`:
  - `PARSE_BACKEND=sonnet`
  - `PARSE_BATCH_ENABLED=true`
  - `PARSE_BATCH_FILE_TRANSPORT=inline`
  - `PARSE_BATCH_POLL_MINUTES=1`
  - `PARSE_BATCH_SUBMIT_LOCAL` = the next quarter hour in Eastern time, e.g. `14:15`.

  Inline is needed because OpenRouter cannot fetch MinIO links. **If the probe found inline is not enabled for the account, skip to Step 5**: the batch cycle can then only be validated on production with one canary document.

  Leave `INTAKE_LOCAL_DIR` unset (S3 intake lane), and start the worker with the WRI key through the wrapper Task B2 used.

- [ ] **Step 3: One nightly upload.** Run the app (`npm run dev`) and upload a 3–5 page PDF from `scripts.make_canary_pdf` on `/admin/upload` with Parse now unticked. Expect each of these in turn:
  - the document page shows "Waiting for tonight's parse batch (N pages)";
  - worker health shows `waiting`;
  - at the submit time, the worker log has `batch …: submitted N pages`, and the page shows "In tonight's parse batch";
  - within the batch's run time (often minutes, at most 24h), the log has `N returned`, the job runs on to `publish`, and `parse_batches` shows `collected` with a `billed_cost`.

- [ ] **Step 4: One immediate upload, and the switch.** Upload another canary with Parse now ticked: it parses at once, with no `parse_batches` row. Upload a third unticked one, then press Re-ingest now on its page before the submit time: it parses at once. Set `PARSE_BATCH_ENABLED=false`, restart the worker, upload a fourth: it parses at once (kill switch).

- [ ] **Step 5: The leftovers' failure pages, in real time.** On the local stack, put the 7 leftover PDFs from Task B2 in MinIO intake (`aws --endpoint-url http://localhost:9002 s3 cp <file> s3://<local bucket>/intake/`) with `PARSE_BATCH_ENABLED=false`. Expect each to reach `searchable` or `needs_review` with no job error. Check `parse_notes` against the spec's section 8 table:
  - the 4 oversized documents list their pages under `image`;
  - 173A and `2017_en-performance-tracking…_00071` show their pages done (`pdf`) or `split`;
  - 59A lists page 43 under `fallback`.

  Record the document → `parse_notes` table and the total cost in `docs/research/2026-12-<dd>-parse-batch-local-validation.md`.

- [ ] **Step 6: Commit the record**

```bash
git add docs/research/
git commit -m "research(parse): local-stack validation of the batch cycle and the leftovers"
```

### Task F4: Pull request to `qa`

- [ ] **Step 1:** `git push -u origin worktree-large-doc-ingestion`, then `gh pr create --base qa --title "Large-document parsing and nightly OpenRouter batch parse" --body-file <scratch file>`. The body must:
  - summarise the spec;
  - list the research records (probe, parity, local validation);
  - state that `PARSE_BATCH_ENABLED` defaults to `false`, so merging changes no environment's behaviour except the ladder for real-time sonnet parses;
  - give the rollout in Task F5.

  **Ask the user before pushing.** Merging to `qa` deploys QA. The QA worker's desired count is 0 and QA runs `pypdf`, so the QA deploy exercises only the app tier and the migration.

### Task F5: Production rollout and the leftovers (operator; follow `docs/runbooks/production-release.md` start to finish)

Production deploys on a push to `production`, with no approval gate. **Every step here needs the user's explicit go-ahead at the time.**

- [ ] **Step 1: Release with the batch off.** Follow the release runbook: branch reconciliation, pending ops, the migration (`1797000000000-ParsePages`), and the live image SHA check with `scripts/ecs-await-deploy.sh`. Restart the ingestion worker as its §0 says. With `PARSE_BATCH_ENABLED` unset, production now parses in real time through the ladder.

- [ ] **Step 2: Re-parse the 7 leftovers, in real time.**
  - Dry run: `./scripts/with-remote-env.sh production bash -c 'cd search-service && ./venv/bin/python -m scripts.reingest_all --ids <7 ids> --reparse --immediate'`. Read the script's docstring for its dry-run or apply flag; follow it.
  - Watch the jobs. Each document should reach searchable (or needs_review), with `parse_backend='sonnet'` and the `parse_notes` the local run predicted.
  - Then run `./scripts/fingerprint-corpus.sh production` for the record. The withdrawn `+gs300` row is left alone.

- [ ] **Step 3: Enable nightly.** Add `"PARSE_BATCH_ENABLED" = "true"` (and the transport Task B2 chose) to `ingestion_worker_environment_variables` in `terraform/environments/production.tfvars`. Release it through the runbook. If the release happens during the day, the first batch is submitted at once (catch-up), which is expected.

- [ ] **Step 4: Watch the first night.** The next morning, run the §16 health queries:
  - one `parse_batches` row for the date, `collected`;
  - no parked jobs left, unless pages were held by the cap;
  - `billed_cost` near half the real-time rate per page.

  If anything is off, use the kill switch (§16) and tell the user.
