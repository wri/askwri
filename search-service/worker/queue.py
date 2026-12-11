"""ingestion_jobs queue operations. One job = one document through all stages.

Claim model: status='queued' rows are claimable; FOR UPDATE SKIP LOCKED makes
concurrent workers safe. `stage` records the last COMPLETED stage (NULL at
enqueue); status transitions: queued -> running -> queued (next stage) ...
-> done | needs_review | error.
A deferred parse (`defer`) waits in queued with awaiting_batch=true; the claim
skips it until worker/parsing/batch.py or an admin 'Re-ingest now' clears the
flag. A re-upload of the document also clears it (a new content_hash has no
pages in the batch, so nothing else ever would).
"""
import logging
import uuid
from typing import Optional, Tuple

from psycopg.types.json import Jsonb

from app.db import get_pool
from worker.stages import STAGE_ORDER

logger = logging.getLogger(__name__)

_CLAIM_SQL = """
    UPDATE ingestion_jobs
    SET status = 'running', updated_at = now()
    WHERE id = (
        SELECT id FROM ingestion_jobs
        WHERE status = 'queued' AND NOT awaiting_batch
        ORDER BY created_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    RETURNING id, document_id, stage, attempts
"""


def enqueue(conn, document_id, model_versions: dict | None = None, parse_mode: str = "nightly") -> uuid.UUID:
    """Insert a queued job for a document (idempotent: returns the open job if one exists).

    Open = queued|running only. A parked needs_review job does NOT block a fresh
    drop of fixed content. The partial unique index ingestion_jobs_one_open_per_doc
    is the arbiter: ON CONFLICT (document_id) WHERE <index predicate> makes the
    open-job check and the insert one atomic statement (no enqueue race) — same
    approach as reenqueueIngestion in src/db/queries/documentsAdmin.ts.

    parse_mode='immediate' on an already-open job switches it: the parse stage
    reads the mode off the running job, so the switch has to land here.

    An existing open job is also released from the nightly batch: a re-upload of
    changed content returns this job, and the batch only ever selects pages
    matching the document's CURRENT content_hash, so a job parked for the old
    one would wait forever. Clearing the flag is safe — the parse stage
    re-evaluates on the next claim and re-defers if pages are still outstanding.

    The switch reaches the parse stage only. A job that has already completed
    'parse' is not interrupted: it publishes the text it already has, and the
    document is parsed again only by a later ingest.
    """
    job_id = uuid.uuid4()
    row = conn.execute(
        """INSERT INTO ingestion_jobs (id, document_id, stage, status, model_versions, parse_mode)
           VALUES (%s, %s, NULL, 'queued', %s, %s)
           ON CONFLICT (document_id) WHERE status IN ('queued', 'running') DO NOTHING
           RETURNING id""",
        (job_id, document_id, Jsonb(model_versions or {}), parse_mode),
    ).fetchone()
    if row:
        return row[0]
    existing = conn.execute(
        """SELECT id FROM ingestion_jobs
           WHERE document_id = %s AND status IN ('queued', 'running')""",
        (document_id,),
    ).fetchone()
    if existing:
        conn.execute(
            """UPDATE ingestion_jobs
               SET awaiting_batch = false, updated_at = now(),
                   parse_mode = CASE WHEN %s::text = 'immediate' THEN 'immediate'
                                     ELSE parse_mode END
               WHERE id = %s""",
            (parse_mode, existing[0]),
        )
        return existing[0]
    # The open job that blocked the INSERT finished between the INSERT and the
    # SELECT — retry the INSERT once.
    row = conn.execute(
        """INSERT INTO ingestion_jobs (id, document_id, stage, status, model_versions, parse_mode)
           VALUES (%s, %s, NULL, 'queued', %s, %s)
           ON CONFLICT (document_id) WHERE status IN ('queued', 'running') DO NOTHING
           RETURNING id""",
        (job_id, document_id, Jsonb(model_versions or {}), parse_mode),
    ).fetchone()
    if row:
        return row[0]
    raise RuntimeError(
        f"enqueue: could not create or find an open ingestion job for document {document_id}"
    )


def parse_mode_for(conn, document_id) -> str:
    """The running job's parse_mode; 'immediate' when no job is running (a
    stage invoked directly, as tests and scripts do)."""
    row = conn.execute(
        """SELECT parse_mode FROM ingestion_jobs WHERE document_id = %s AND status = 'running'
           ORDER BY created_at DESC LIMIT 1""", (document_id,)).fetchone()
    return row[0] if row else "immediate"


def claim_job() -> Optional[Tuple]:
    with get_pool().connection() as conn:
        return conn.execute(_CLAIM_SQL).fetchone()


def reap_stale_jobs(conn, max_age_minutes: int = 15) -> list:
    """Requeue jobs stuck in 'running' (worker died mid-stage). Stages are
    idempotent, so a requeue is safe. updated_at is touched on every transition
    (claim/advance/fail), so age is measured from the last transition. Returns
    the reclaimed job ids. Threshold comes from settings.worker_reap_minutes
    (the poll loop passes it explicitly)."""
    rows = conn.execute(
        """UPDATE ingestion_jobs SET status = 'queued'
           WHERE status = 'running' AND updated_at < now() - make_interval(mins => %s)
           RETURNING id""",
        (max_age_minutes,),
    ).fetchall()
    return [r[0] for r in rows]


def next_stage(completed_stage: Optional[str]) -> str:
    if completed_stage is None:
        return STAGE_ORDER[0]
    if completed_stage == STAGE_ORDER[-1]:
        raise RuntimeError(
            f"already at terminal stage '{completed_stage}'; the job should be "
            "done (mark_done), not re-queued for a next stage"
        )
    return STAGE_ORDER[STAGE_ORDER.index(completed_stage) + 1]


def advance(job_id, completed_stage: str) -> None:
    """Stage done; requeue for the next stage.

    This and the mark_* transitions below carry AND status = 'running': a job
    reaped (running -> queued) and reclaimed by another worker can't be flipped
    backward by the original worker's late write. The guarded UPDATE simply
    no-ops and the late worker's work is discarded (stages are idempotent).
    """
    with get_pool().connection() as conn:
        conn.execute(
            """UPDATE ingestion_jobs
               SET status = 'queued', stage = %s, attempts = 0, error = NULL, updated_at = now()
               WHERE id = %s AND status = 'running'""",
            (completed_stage, job_id),
        )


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


def mark_done(job_id, completed_stage: str) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            """UPDATE ingestion_jobs SET status='done', stage=%s, error=NULL, updated_at=now()
               WHERE id=%s AND status='running'""",
            (completed_stage, job_id),
        )


def mark_needs_review(job_id, at_stage: str) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            """UPDATE ingestion_jobs SET status='needs_review', stage=%s, updated_at=now()
               WHERE id=%s AND status='running'""",
            (at_stage, job_id),
        )


def mark_failed(job_id, at_stage: str, error: str, attempts: int, max_attempts: int) -> None:
    """Retry (requeue, attempts+1) until max_attempts, then status='error'."""
    new_attempts = attempts + 1
    status = "error" if new_attempts >= max_attempts else "queued"
    with get_pool().connection() as conn:
        conn.execute(
            """UPDATE ingestion_jobs
               SET status=%s, attempts=%s, error=%s, updated_at=now()
               WHERE id=%s AND status='running'""",
            (status, new_attempts, error[:2000], job_id),
        )
    logger.warning(f"job {job_id} stage '{at_stage}' -> {status} (attempt {new_attempts}): {error[:200]}")
