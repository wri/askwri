"""Integration tests for worker.queue against a scratch database.

Uses the same hermetic pattern as test_migration_script.py:
  - Create askwri_worker_test scratch DB
  - Apply TypeORM migrations via subprocess
  - Point DATABASE_URL at it; reset app.db._pool
  - Never touch the qa database

Skip guard: requires DATABASE_URL (same convention as migration tests).
"""
import os
import subprocess
import time
import uuid

import psycopg
import pytest

from tests.conftest import _check_db_required

# ---------------------------------------------------------------------------
# Module-level loud-skip guard
# ---------------------------------------------------------------------------
_check_db_required()

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"),
    reason="DATABASE_URL not set — skipping worker queue integration tests",
)

# ---------------------------------------------------------------------------
# Constants — distinct scratch DB name to avoid colliding with askwri_test
# ---------------------------------------------------------------------------
_SUPERDB_URL = "postgresql://askwri:password@localhost:5432/postgres"
_TEST_DB = "askwri_worker_test"
_TEST_DB_URL = f"postgresql://askwri:password@localhost:5432/{_TEST_DB}"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _reset_app_state(db_url: str) -> None:
    """Point app settings + connection pool at db_url."""
    os.environ["DATABASE_URL"] = db_url
    from app.config import get_settings
    get_settings.cache_clear()
    import app.db as _db
    if _db._pool is not None:
        try:
            _db._pool.close()
        except Exception:
            pass
    _db._pool = None


def _insert_document(conn) -> uuid.UUID:
    """Insert a minimal documents row; returns its id."""
    doc_id = uuid.uuid4()
    conn.execute(
        """INSERT INTO documents (id, external_id, s3_key, status)
           VALUES (%s, %s, %s, 'draft')""",
        (doc_id, f"ext-{doc_id}", f"pdfs/{doc_id}.pdf"),
    )
    return doc_id


# ---------------------------------------------------------------------------
# Session fixture: create/drop scratch DB + apply TypeORM schema
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def worker_test_db():
    """Create askwri_worker_test, apply migrations, yield URL, then drop."""
    # Save the ambient DATABASE_URL: this fixture points the app at a scratch
    # DB and drops it on teardown, so without restoring, later modules would
    # connect to a dropped DB.
    orig_db_url = os.environ.get("DATABASE_URL")
    with psycopg.connect(_SUPERDB_URL, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
        conn.execute(f"CREATE DATABASE {_TEST_DB}")

    env = {
        **os.environ,
        "DATABASE_URL": _TEST_DB_URL,
        "DATABASE_SSL": "false",
        "DOTENV_CONFIG_PATH": "",
    }
    result = subprocess.run(
        ["npm", "run", "migration:run"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"migration:run failed (exit {result.returncode}):\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )

    yield _TEST_DB_URL

    with psycopg.connect(_SUPERDB_URL, autocommit=True) as conn:
        conn.execute(
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname='{_TEST_DB}' AND pid <> pg_backend_pid()"
        )
        conn.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
    if orig_db_url is not None:
        _reset_app_state(orig_db_url)
    else:
        os.environ.pop("DATABASE_URL", None)
        from app.config import get_settings
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Function-scoped fixture: clean tables + point app at scratch DB each test
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_db(worker_test_db, monkeypatch):
    """Truncate ingestion_jobs and documents before each test."""
    _reset_app_state(worker_test_db)
    with psycopg.connect(worker_test_db) as conn:
        conn.execute("TRUNCATE ingestion_jobs CASCADE")
        conn.execute("TRUNCATE documents CASCADE")
        conn.commit()
    yield
    # Restore pool so other test modules aren't affected
    import app.db as _db
    if _db._pool is not None:
        try:
            _db._pool.close()
        except Exception:
            pass
    _db._pool = None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestWorkerQueue:

    def test_enqueue_is_idempotent_while_open(self, worker_test_db):
        """Enqueue twice while open → one row; after mark_done → second row allowed."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            conn.commit()

        with psycopg.connect(worker_test_db) as conn:
            job_id_1 = queue.enqueue(conn, doc_id)
            conn.commit()

        with psycopg.connect(worker_test_db) as conn:
            job_id_2 = queue.enqueue(conn, doc_id)
            conn.commit()

        assert job_id_1 == job_id_2, "Second enqueue should return existing job id"

        with psycopg.connect(worker_test_db) as conn:
            count = conn.execute("SELECT count(*) FROM ingestion_jobs").fetchone()[0]
        assert count == 1

        # After marking done, a new enqueue should create a second row
        # (mark_done requires status='running', so claim first)
        assert queue.claim_job() is not None
        queue.mark_done(job_id_1, "publish")

        with psycopg.connect(worker_test_db) as conn:
            job_id_3 = queue.enqueue(conn, doc_id)
            conn.commit()

        assert job_id_3 != job_id_1, "After done, enqueue should create a new job"
        with psycopg.connect(worker_test_db) as conn:
            count = conn.execute("SELECT count(*) FROM ingestion_jobs").fetchone()[0]
        assert count == 2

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

    def test_claim_sets_running_and_skips_locked(self, worker_test_db):
        """Claim sets status=running on oldest job; second claim gets second job."""
        from worker import queue

        # Insert two documents and enqueue using SEPARATE connections so they
        # get distinct created_at timestamps.
        with psycopg.connect(worker_test_db) as conn:
            doc_id_1 = _insert_document(conn)
            conn.commit()

        with psycopg.connect(worker_test_db) as conn:
            queue.enqueue(conn, doc_id_1)
            conn.commit()

        # Small sleep to ensure distinct created_at ordering
        time.sleep(0.05)

        with psycopg.connect(worker_test_db) as conn:
            doc_id_2 = _insert_document(conn)
            conn.commit()

        with psycopg.connect(worker_test_db) as conn:
            queue.enqueue(conn, doc_id_2)
            conn.commit()

        # First claim
        claimed_1 = queue.claim_job()
        assert claimed_1 is not None
        job_id_c1, doc_c1, stage_c1, attempts_c1 = claimed_1

        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE id = %s", (job_id_c1,)
            ).fetchone()
        assert row[0] == "running"

        # Second claim gets the other job
        claimed_2 = queue.claim_job()
        assert claimed_2 is not None
        job_id_c2, doc_c2, stage_c2, attempts_c2 = claimed_2
        assert job_id_c2 != job_id_c1

        # No more claimable jobs
        claimed_3 = queue.claim_job()
        assert claimed_3 is None

    def test_full_stage_walk(self, worker_test_db):
        """Advance through all stages; final mark_done sets status=done."""
        from worker import queue
        from worker.stages import STAGE_ORDER

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            queue.enqueue(conn, doc_id)
            conn.commit()

        claimed = queue.claim_job()
        assert claimed is not None
        job_id, _, stage, _ = claimed

        # Walk through each stage
        for i, stage_name in enumerate(STAGE_ORDER):
            # The claimed job should be running; next_stage from last completed
            current_next = queue.next_stage(stage)
            assert current_next == stage_name

            if stage_name == STAGE_ORDER[-1]:
                queue.mark_done(job_id, stage_name)
            else:
                queue.advance(job_id, stage_name)
                # Re-claim for next stage
                claimed = queue.claim_job()
                assert claimed is not None, f"Failed to claim after stage {stage_name}"
                job_id, _, stage, _ = claimed

        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status, stage FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        assert row[0] == "done"
        assert row[1] == STAGE_ORDER[-1]

    def test_retry_then_error(self, worker_test_db):
        """mark_failed increments attempts; at max_attempts transitions to error."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            queue.enqueue(conn, doc_id)
            conn.commit()

        claimed = queue.claim_job()
        assert claimed is not None
        job_id, _, stage, attempts = claimed
        assert attempts == 0

        # First failure: attempts becomes 1, still queued (max=3)
        queue.mark_failed(job_id, "parse", "err1", attempts=0, max_attempts=3)
        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status, attempts FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        assert row[0] == "queued"
        assert row[1] == 1

        # Claim again (it's queued again), fail a second time
        claimed = queue.claim_job()
        assert claimed is not None
        job_id2, _, stage2, attempts2 = claimed
        assert job_id2 == job_id
        assert attempts2 == 1

        queue.mark_failed(job_id, "parse", "err2", attempts=1, max_attempts=3)
        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status, attempts FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        assert row[0] == "queued"
        assert row[1] == 2

        # Third failure: new_attempts=3 >= max_attempts=3 → status=error
        claimed = queue.claim_job()
        assert claimed is not None
        queue.mark_failed(job_id, "parse", "err3", attempts=2, max_attempts=3)
        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status, attempts FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        assert row[0] == "error"
        assert row[1] == 3

    def test_needs_review_not_claimable(self, worker_test_db):
        """A job in needs_review status must not be claimable."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            queue.enqueue(conn, doc_id)
            conn.commit()

        claimed = queue.claim_job()
        assert claimed is not None
        job_id, _, _, _ = claimed

        queue.mark_needs_review(job_id, "classify")

        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        assert row[0] == "needs_review"

        # No queued jobs remain → claim returns None
        result = queue.claim_job()
        assert result is None

    def test_needs_review_does_not_block_reenqueue(self, worker_test_db):
        """A parked needs_review job must NOT block a fresh enqueue
        (re-ingest of fixed content)."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            job_id_1 = queue.enqueue(conn, doc_id)
            conn.commit()

        claimed = queue.claim_job()
        assert claimed is not None
        queue.mark_needs_review(job_id_1, "publish")

        with psycopg.connect(worker_test_db) as conn:
            job_id_2 = queue.enqueue(conn, doc_id)
            conn.commit()

        assert job_id_2 != job_id_1, "needs_review job should not block a new enqueue"
        with psycopg.connect(worker_test_db) as conn:
            queued = conn.execute(
                "SELECT count(*) FROM ingestion_jobs WHERE document_id = %s AND status = 'queued'",
                (doc_id,),
            ).fetchone()[0]
        assert queued == 1

    def test_reap_stale_jobs_requeues_old_running(self, worker_test_db):
        """A 'running' job whose updated_at is older than the cutoff is
        requeued; a fresh running job is left alone."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id_stale = _insert_document(conn)
            stale_job_id = queue.enqueue(conn, doc_id_stale)
            doc_id_fresh = _insert_document(conn)
            fresh_job_id = queue.enqueue(conn, doc_id_fresh)
            conn.execute(
                """UPDATE ingestion_jobs SET status = 'running',
                   updated_at = now() - interval '30 minutes' WHERE id = %s""",
                (stale_job_id,),
            )
            conn.execute(
                "UPDATE ingestion_jobs SET status = 'running' WHERE id = %s",
                (fresh_job_id,),
            )
            conn.commit()

        with psycopg.connect(worker_test_db) as conn:
            reclaimed = queue.reap_stale_jobs(conn, max_age_minutes=15)
            conn.commit()

        assert reclaimed == [stale_job_id]

        with psycopg.connect(worker_test_db) as conn:
            stale_status = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE id = %s", (stale_job_id,)
            ).fetchone()[0]
            fresh_status = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE id = %s", (fresh_job_id,)
            ).fetchone()[0]
        assert stale_status == "queued", "stale running job should be requeued"
        assert fresh_status == "running", "fresh running job should be untouched"

    def test_done_job_not_resurrected_by_late_writes(self, worker_test_db):
        """By-id transitions require status='running': a reaped-and-superseded
        worker's late advance/mark_failed/mark_needs_review/mark_done must not
        flip a finished job backward."""
        from worker import queue

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            job_id = queue.enqueue(conn, doc_id)
            conn.commit()

        assert queue.claim_job() is not None
        queue.mark_done(job_id, "publish")

        # Late writes from the original (reaped) worker are all discarded
        queue.advance(job_id, "embed")
        queue.mark_failed(job_id, "embed", "late failure", attempts=0, max_attempts=3)
        queue.mark_needs_review(job_id, "classify")
        queue.mark_done(job_id, "embed")

        with psycopg.connect(worker_test_db) as conn:
            row = conn.execute(
                "SELECT status, stage, attempts, error FROM ingestion_jobs WHERE id = %s",
                (job_id,),
            ).fetchone()
        assert row[0] == "done", "late writes must not change a done job's status"
        assert row[1] == "publish", "late writes must not change a done job's stage"
        assert row[2] == 0, "late mark_failed must not increment attempts"
        assert row[3] is None, "late mark_failed must not record an error"

        # And the done job is not claimable again
        assert queue.claim_job() is None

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

    def test_a_reparse_releases_the_job_parked_for_the_batch(self, worker_test_db):
        """--reparse deletes the pages the job was waiting for: an open job left
        awaiting_batch can never be claimed again, so the reparse clears it."""
        from scripts import reingest_all as ra
        from worker import queue
        with psycopg.connect(worker_test_db) as conn:
            d = _insert_document(conn)
            j = queue.enqueue(conn, d)
            conn.execute("UPDATE ingestion_jobs SET awaiting_batch = true WHERE id = %s", (j,))
            conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key)
                            VALUES (%s, 'h', 1, 'k')""", (d,))
            conn.commit()
        assert queue.claim_job() is None                       # parked behind the batch
        assert ra.reingest_all([str(d)], reparse=True) == 1
        assert self._job(worker_test_db, j) == ("queued", None, 0, False)
        assert queue.claim_job()[0] == j

    def test_a_reupload_of_changed_content_releases_the_parked_job(self, worker_test_db):
        """intake_s3's ON CONFLICT updates documents.content_hash and returns the
        open job unchanged. Nothing else clears awaiting_batch for the new hash
        (the batch only selects pages matching it), so enqueue must."""
        from worker import queue
        with psycopg.connect(worker_test_db) as conn:
            d = _insert_document(conn)
            conn.execute("UPDATE documents SET content_hash = 'old' WHERE id = %s", (d,))
            j = queue.enqueue(conn, d)
            conn.execute("UPDATE ingestion_jobs SET awaiting_batch = true WHERE id = %s", (j,))
            conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key)
                            VALUES (%s, 'old', 1, 'k')""", (d,))
            conn.commit()
        assert queue.claim_job() is None                       # parked behind the batch
        with psycopg.connect(worker_test_db) as conn:
            conn.execute("UPDATE documents SET content_hash = 'new' WHERE id = %s", (d,))
            assert queue.enqueue(conn, d) == j
            conn.commit()
        assert self._job(worker_test_db, j) == ("queued", None, 0, False)
        assert queue.claim_job()[0] == j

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

    def test_withdrawn_document_job_skipped_without_running_stages(self, worker_test_db):
        """process_one_job on a withdrawn document marks the job done without
        running any stage; the document stays withdrawn."""
        from worker import queue
        from worker.main import process_one_job

        with psycopg.connect(worker_test_db) as conn:
            doc_id = _insert_document(conn)
            job_id = queue.enqueue(conn, doc_id)
            conn.execute(
                "UPDATE documents SET status = 'withdrawn' WHERE id = %s", (doc_id,)
            )
            conn.commit()

        worked = process_one_job()
        assert worked is True

        with psycopg.connect(worker_test_db) as conn:
            job_status = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE id = %s", (job_id,)
            ).fetchone()[0]
            doc_status = conn.execute(
                "SELECT status FROM documents WHERE id = %s", (doc_id,)
            ).fetchone()[0]
        assert job_status == "done", "job must not be left stuck"
        assert doc_status == "withdrawn", "document must stay withdrawn"

        # Nothing left to claim
        assert queue.claim_job() is None


class TestNextStageBounds:
    """Unit tests for queue.next_stage bounds checking (no DB required)."""

    def test_next_stage_from_none_returns_first(self):
        from worker import queue
        from worker.stages import STAGE_ORDER
        assert queue.next_stage(None) == STAGE_ORDER[0]

    def test_next_stage_terminal_raises_runtime_error(self):
        """next_stage at the terminal stage ('publish') must raise a clear
        RuntimeError, not an opaque IndexError (NEW-P2-6)."""
        from worker import queue
        from worker.stages import STAGE_ORDER
        with pytest.raises(RuntimeError, match="terminal stage"):
            queue.next_stage(STAGE_ORDER[-1])

    def test_next_stage_unknown_raises_value_error(self):
        """An unknown stage name raises ValueError (list.index), not IndexError."""
        from worker import queue
        with pytest.raises(ValueError):
            queue.next_stage("nonexistent_stage")
