"""Nightly OpenRouter batch for parse pages (spec 5).

tick(), once per worker loop (worker/main.py):
  submit     once per Eastern date (due_date), when PARSE_BATCH_ENABLED and the
             backend is sonnet
  release    whenever the batch cannot take work (the kill switch, or a
             non-sonnet backend): waiting jobs with nothing in a batch go back
             to the claim and parse in real time
  collect    every parse_batch_poll_minutes: finished batches -> pages
             'returned'; batches older than parse_batch_stale_hours (including
             a row a crash left 'submitting') -> their pages to real time

One night is one batch. Pages past PARSE_BATCH_MAX_PAGES or MAX_BATCH_BYTES
wait for the next night, first in line (held_by_cap). Anything that goes wrong
with a batch or one of its items sends the pages to real time, never to another
night — except an HTTP 402 on submit (the account's balance does not cover the
batch's estimate yet): those pages stay waiting and are retried the next night,
because real-time parsing costs double and the balance may be topped up.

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
from worker.parsing import batch_client, notify, pagefiles, policy
from worker.parsing.openrouter import FINISH

logger = logging.getLogger(__name__)

LOCK_KEY = 7_041_215_001               # pg advisory lock: one submitter at a time
MAX_BATCH_BYTES = 190 * 1024 * 1024    # OpenRouter accepts 200 MB per batch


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
    """The batch reply came from the pinned model: the OpenRouter slug (dated or
    not; the batch object reports the dated one) or the Anthropic id with an
    optional date suffix."""
    if not model:
        return False
    return (model == settings.parse_openrouter_model or model == settings.parse_model
            or model.startswith(settings.parse_model + "-")
            or model.startswith(settings.parse_openrouter_model + "-"))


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


def _not_readable_yet(exc: Exception) -> bool:
    """OpenRouter's 503 for a batch that was just accepted and is not readable
    yet. A normal state for a fresh batch, not a failure."""
    return getattr(exc, "status", None) == 503 and "not readable yet" in str(exc)


# A document's current pages that a batch has not finished and that hold its
# job back. A submitted page always holds it. Oversized pages never go in a
# batch, and an immediate job's pending pages are parsed in real time on the next
# claim, so neither waits.
_STILL_WAITING = """EXISTS (
    SELECT 1 FROM parse_pages p JOIN documents d ON d.id = p.document_id
    WHERE p.document_id = j.document_id
      AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)
      AND (p.status = 'submitted'
           OR (j.parse_mode <> 'immediate' AND p.status = 'pending' AND NOT p.oversized)))"""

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
    # Leaving the nightly batch: these pages are no longer parked for a 402.
    conn.execute("""UPDATE parse_pages SET parked_at = NULL
                    WHERE document_id = ANY(%s) AND status = 'pending'""", (ids,))
    logger.warning("batch: %d documents go to real time (%s)", len(ids), reason)


def _release(conn, document_ids) -> int:
    """Clear awaiting_batch for documents with nothing left for a batch."""
    ids = list(set(document_ids))
    if not ids:
        return 0
    return conn.execute(
        f"""UPDATE ingestion_jobs j SET awaiting_batch = false, updated_at = now()
            WHERE j.status = 'queued' AND j.awaiting_batch AND j.document_id = ANY(%s)
              AND NOT {_STILL_WAITING}""", (ids,)).rowcount


def _pending_counts(conn) -> tuple[int, int]:
    """Documents and pages still waiting for a later night's batch."""
    row = conn.execute(
        """SELECT count(DISTINCT p.document_id), count(*)
           FROM parse_pages p
           JOIN ingestion_jobs j ON j.document_id = p.document_id
                AND j.status = 'queued' AND j.awaiting_batch
           JOIN documents d ON d.id = p.document_id
           WHERE p.status = 'pending' AND NOT p.oversized
             AND d.status <> 'withdrawn'
             AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)"""
    ).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def _stuck_counts(conn) -> tuple[int, int]:
    """Waiting jobs whose pages are all 'returned' (the batch answered) but
    that are still parked: nothing is pending or submitted, so no later night
    will ever pick them up. A job with 'submitted' pages is in flight, not
    stuck, and is not counted here.

    Scoped to the document's CURRENT content hash and excluding withdrawn
    documents, like _pending_counts: parse-page rows survive a re-upload, so
    an old batch's 'returned' rows must not make a fresh job look stalled or
    alert on a withdrawn document."""
    row = conn.execute(
        """SELECT count(DISTINCT j.document_id), count(p.id)
           FROM ingestion_jobs j
           JOIN documents d ON d.id = j.document_id
           JOIN parse_pages p ON p.document_id = j.document_id
                AND p.status = 'returned'
                AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)
           WHERE j.status = 'queued' AND j.awaiting_batch
             AND d.status <> 'withdrawn'
             AND NOT EXISTS (
                 SELECT 1 FROM parse_pages q
                 WHERE q.document_id = j.document_id
                   AND (d.content_hash IS NULL OR q.content_hash = d.content_hash)
                   AND (q.status = 'submitted'
                        OR (q.status = 'pending' AND NOT q.oversized)))"""
    ).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def _unsend(conn, batch_row_id, reason: str, status: str) -> tuple[int, int]:
    """A batch that will not return: its pages back to pending, their documents
    to real time, the row closed with `status` (abandoned | orphaned). Returns
    (affected pages, affected documents)."""
    docs = [r[0] for r in conn.execute(
        "SELECT DISTINCT document_id FROM parse_pages WHERE batch_id = %s AND status = 'submitted'",
        (batch_row_id,)).fetchall()]
    n = conn.execute("""UPDATE parse_pages SET status = 'pending', batch_id = NULL, error = %s, updated_at = now()
                    WHERE batch_id = %s AND status = 'submitted'""", (f"batch: {reason}"[:2000], batch_row_id)).rowcount
    conn.execute("UPDATE parse_batches SET status = %s, error = %s, completed_at = now() WHERE id = %s",
                 (status, reason[:2000], batch_row_id))
    _to_real_time(conn, docs, reason)
    return n, len(docs)


def _park(conn, batch_row_id, reason: str, now: datetime) -> tuple[int, int]:
    """A batch the account cannot pay for yet (HTTP 402): its pages back to
    pending and the row closed as abandoned, but the documents are LEFT waiting
    (awaiting_batch stays true) so the next night's submit retries them.

    Unlike _unsend this does not send them to real time: a 402 is a balance
    that has not been topped up yet, not a broken batch, and real-time parsing
    costs double. The row still closes, so submit() does not retry tonight
    (one batch per Eastern date); the next date is a fresh attempt. Returns
    (affected pages, affected documents).

    parked_at records the FIRST 402 for each page and is kept across nightly
    retries (coalesce), so _release_expired_parked can measure how long the
    balance has been unavailable. updated_at cannot: submit() and _park() both
    refresh it on every attempt."""
    docs = [r[0] for r in conn.execute(
        "SELECT DISTINCT document_id FROM parse_pages WHERE batch_id = %s AND status = 'submitted'",
        (batch_row_id,)).fetchall()]
    n = conn.execute("""UPDATE parse_pages SET status = 'pending', batch_id = NULL, error = %s,
                               parked_at = coalesce(parked_at, %s), updated_at = now()
                    WHERE batch_id = %s AND status = 'submitted'""",
                     (f"batch: {reason}"[:2000], now, batch_row_id)).rowcount
    conn.execute("UPDATE parse_batches SET status = 'abandoned', error = %s, completed_at = now() WHERE id = %s",
                 (reason[:2000], batch_row_id))
    return n, len(docs)


def _release_expired_parked(conn, now: datetime, retry_days: int) -> tuple[int, int, list]:
    """Release nightly jobs after repeated 402s have left them parked too long.

    The 402 path intentionally waits for the next night, but an indefinitely
    unavailable balance or a stopped nightly schedule must not strand jobs.
    parked_at is the first 402 (see _park), so a persistent 402 reaches the
    cutoff even though every nightly retry refreshes updated_at. Only the
    document's CURRENT content hash counts: a re-upload keeps the old rows, and
    an old 402 must not switch the new content's job to real time before it has
    had any nightly attempts. Withdrawn documents are excluded: _to_real_time
    clears awaiting_batch, which would make _close_orphans skip them and leave
    a withdrawn document's job claimable. Returns (affected pages, affected
    documents, document IDs).
    """
    cutoff = now - timedelta(days=retry_days)
    rows = conn.execute(
        """SELECT p.document_id, count(*)
           FROM parse_pages p
           JOIN documents d ON d.id = p.document_id
           JOIN ingestion_jobs j ON j.document_id = p.document_id
           WHERE p.status = 'pending'
             AND p.parked_at IS NOT NULL
             AND p.parked_at <= %s
             AND (d.content_hash IS NULL OR p.content_hash = d.content_hash)
             AND d.status <> 'withdrawn'
             AND j.status = 'queued' AND j.awaiting_batch
             AND j.parse_mode = 'nightly'
           GROUP BY p.document_id""",
        (cutoff,),
    ).fetchall()
    docs = [row[0] for row in rows]
    pages = sum(int(row[1]) for row in rows)
    _to_real_time(conn, docs, f"HTTP 402 persisted for {retry_days} days")
    return pages, len(docs), docs


def _item(page_id, key: str, transport: str) -> dict:
    if transport == "inline":
        source = {"type": "base64", "media_type": "application/pdf",
                  "data": base64.b64encode(pagefiles.get(key)).decode()}
    else:
        source = {"type": "url", "url": pagefiles.url(key)}
    return {"custom_id": str(page_id), "body": policy.batch_message_params(source)}


def _build(take: list, transport: str) -> list:
    """Items in claim order, stopping before MAX_BATCH_BYTES (one night is one
    batch; the caller returns the pages past the limit to the next night)."""
    items, size = [], 2
    for pid, key in take:
        it = _item(pid, key, transport)
        n = len(json.dumps(it)) + 2
        if items and size + n > MAX_BATCH_BYTES:
            break
        items.append(it)
        size += n
    return items


def _apply(row_id, items: dict, billed: float, s) -> None:
    """Store a finished batch's replies as 'returned' pages for the ladder."""
    with get_pool().connection() as conn:
        pages = conn.execute(
            "SELECT id, document_id FROM parse_pages WHERE batch_id = %s AND status = 'submitted'",
            (row_id,)).fetchall()
        got, failed = [], 0
        document_by_page = {page_id: document_id for page_id, document_id in pages}
        failed_documents = set()
        for page_id, _doc in pages:
            message, problem = _body(items.get(str(page_id)))
            if message is not None and not _served_ok(message.get("model"), s):
                message, problem = None, f"served {message.get('model')!r}"
            if message is None:
                # 'returned' with no text: the ladder parses it in real time.
                failed += 1
                failed_documents.add(document_by_page[page_id])
                conn.execute("""UPDATE parse_pages SET status = 'returned', text = NULL, finish = NULL,
                                       error = %s, parked_at = NULL, updated_at = now() WHERE id = %s""",
                             (f"batch: {problem}"[:2000], page_id))
                continue
            got.append((page_id, message))
        for (page_id, message), cost in zip(got, _apportion(billed, [_tokens(m) for _, m in got])):
            usage = message.get("usage") or {}
            stop = message.get("stop_reason")
            conn.execute(
                """UPDATE parse_pages SET status = 'returned', text = %s, finish = %s, attempts = attempts + 1,
                          input_tokens = %s, output_tokens = %s, reasoning_tokens = %s, cost = %s, error = NULL,
                          parked_at = NULL, updated_at = now()
                   WHERE id = %s""",
                (_text(message), FINISH.get(stop, stop or "unknown"), usage.get("input_tokens"),
                 usage.get("output_tokens"), (usage.get("output_tokens_details") or {}).get("thinking_tokens"),
                 cost, page_id))
        conn.execute("UPDATE parse_batches SET status = 'collected', billed_cost = %s, error = NULL, "
                     "completed_at = now() WHERE id = %s", (billed, row_id))
        released = _release(conn, [p[1] for p in pages])
        pending_documents, pending_pages = _pending_counts(conn)
        date_row = conn.execute("SELECT eastern_date FROM parse_batches WHERE id = %s",
                                (row_id,)).fetchone()
        eastern_date = str(date_row[0]) if date_row else None
    all_documents = set(document_by_page.values())
    logger.info("batch %s: %d returned, %d failed, billed $%.4f; %d documents ready",
                row_id, len(got), failed, billed, released)
    if failed:
        notify.notify_batch_failure(
            succeeded_documents=len(all_documents - failed_documents),
            retry_next_night_documents=0,
            other_failure_documents=len(failed_documents),
            failed_pages=failed,
            reason="batch items failed; affected pages will be parsed in real time",
            processed_documents=len(all_documents - failed_documents),
            processed_pages=len(pages) - failed,
            pending_documents=pending_documents,
            pending_pages=pending_pages,
            eastern_date=eastern_date,
        )
    else:
        notify.notify_batch_night(
            processed_documents=len(all_documents),
            processed_pages=len(pages),
            pending_documents=pending_documents,
            pending_pages=pending_pages,
            eastern_date=eastern_date,
        )


def _record_collection_error(batch_row_id, reason: str) -> tuple[int, int] | None:
    """Record the first collection error for a batch, returning (pages, documents).

    The collector runs every few minutes. A transient OpenRouter failure is
    retried on the next poll, but sending an SNS alert every poll would create
    notification storms. The row is the de-duplication point: only the FIRST
    error for a batch emits an alert, so an outage whose messages alternate
    (HTTP 502, then ConnectionError, then HTTP 503) alerts once, not every
    poll. A successful collection clears it in _apply, so a later failure after
    recovery alerts again.
    """
    detail = reason[:2000]
    with get_pool().connection() as conn:
        changed = conn.execute(
            """UPDATE parse_batches SET error = %s
               WHERE id = %s AND error IS NULL
               RETURNING id""",
            (detail, batch_row_id),
        ).fetchone()
        if not changed:
            return None
        pages, documents = conn.execute(
            """SELECT count(*), count(DISTINCT document_id)
               FROM parse_pages WHERE batch_id = %s AND status = 'submitted'""",
            (batch_row_id,),
        ).fetchone()
    return int(pages), int(documents)


def collect(now: datetime) -> None:
    s = get_settings()
    stale_before = now - timedelta(hours=s.parse_batch_stale_hours)
    with get_pool().connection() as conn:
        open_rows = conn.execute("""SELECT id, openrouter_batch_id, coalesce(submitted_at, created_at)
                                    FROM parse_batches WHERE status IN ('submitting', 'submitted')
                                    ORDER BY created_at""").fetchall()
    for row_id, ob_id, since in open_rows:
        try:
            stale = since < stale_before
            if ob_id is None:
                # 'submitting' with no OpenRouter id: a crash between the claim
                # and the POST (submit handles every failure it sees itself).
                if stale:
                    with get_pool().connection() as conn:
                        pages, documents = _unsend(conn, row_id, "submit never completed", "orphaned")
                    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=0,
                                                other_failure_documents=documents, failed_pages=pages,
                                                reason="submit never completed")
                continue
            try:
                b = batch_client.get(ob_id)
            except batch_client.BatchAPIError as exc:
                if _not_readable_yet(exc) and now - since < timedelta(
                        minutes=s.parse_batch_readable_grace_minutes):
                    # A batch OpenRouter just accepted is not readable yet: a
                    # normal state, not a failure. Wait for the next poll.
                    continue
                if not stale:
                    raise
                b = {}
            if b.get("status") in batch_client.TERMINAL:
                try:
                    # results() validates no shapes: a null/odd body raises
                    # out of it, and so does a non-numeric usage.cost here.
                    billed = float((b.get("usage") or {}).get("cost") or 0.0)
                    items = {str(it.get("custom_id")): it for it in batch_client.results(ob_id)}
                    # Inside the try: _body/_served_ok raise on a body that is
                    # not an object, and a raised _apply would leave its pages
                    # 'submitted' with nothing left to release them.
                    _apply(row_id, items, billed, s)
                except (batch_client.BatchAPIError, AttributeError, TypeError, ValueError):
                    # Terminal but unreadable: retry while it is fresh, then let
                    # the 30h rule release the pages (abandoned, as above, not
                    # orphaned: OpenRouter answered, it just will not hand over
                    # the results).
                    if not stale:
                        raise
                    with get_pool().connection() as conn:
                        pages, documents = _unsend(
                            conn, row_id, f"results unreadable within {s.parse_batch_stale_hours}h", "abandoned")
                    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=0,
                                                other_failure_documents=documents, failed_pages=pages,
                                                reason="results unreadable")
                    continue
            elif stale:
                with get_pool().connection() as conn:
                    pages, documents = _unsend(
                        conn, row_id, f"not returned within {s.parse_batch_stale_hours}h", "abandoned")
                notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=0,
                                            other_failure_documents=documents, failed_pages=pages,
                                            reason="batch not returned within stale window")
        except Exception as exc:  # noqa: BLE001: one bad batch never blocks the others
            reason = f"collection error: {type(exc).__name__}: {exc}"
            # Bookkeeping is best-effort: a pool timeout or failed UPDATE here
            # must not escape and stop the remaining batches being checked.
            try:
                scope = _record_collection_error(row_id, reason)
            except Exception:  # noqa: BLE001
                logger.exception("batch %s (%s): could not record the collection error", row_id, ob_id)
                scope = None
            if scope:
                pages, documents = scope
                # A fresh-batch poll error leaves every page in the batch: the
                # next poll retries it. Report it as still-retrying, not as
                # documents re-routed to another recovery path.
                notify.notify_batch_failure(
                    succeeded_documents=0,
                    retry_next_night_documents=0,
                    other_failure_documents=0,
                    retrying_documents=documents,
                    failed_pages=pages,
                    reason=reason,
                )
            logger.exception("batch %s (%s): collect failed; retrying at the next poll", row_id, ob_id)


def submit(now: datetime) -> int:
    """Send tonight's batch if it is due and not yet sent. Returns pages sent.

    The claim (date check, page selection, rows marked 'submitted') commits in
    one transaction under an advisory lock, BEFORE the POST. A crash after it
    leaves a 'submitting' row; collect() sends its pages to real time once it
    is older than parse_batch_stale_hours. Submit failures send pages to real
    time immediately except HTTP 402, which waits for another nightly attempt
    and falls back after parse_batch_retry_days to avoid permanent stranding."""
    s = get_settings()
    day = due_date(now, s)
    take, held = [], []
    row_id = None
    empty_night = False
    expired_pages = expired_documents = 0
    with get_pool().connection() as conn:
        with conn.transaction():
            if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
                return 0
            expired_pages, expired_documents, _expired_ids = _release_expired_parked(
                conn, now, s.parse_batch_retry_days)
            _close_orphans(conn)
            if conn.execute("SELECT 1 FROM parse_batches WHERE eastern_date = %s LIMIT 1", (day,)).fetchone():
                pass
            else:
                rows = conn.execute(_SELECT_PENDING).fetchall()
                take, held = rows[:s.parse_batch_max_pages], rows[s.parse_batch_max_pages:]
                if held:
                    conn.execute("UPDATE parse_pages SET held_by_cap = true WHERE id = ANY(%s)",
                                 ([r[0] for r in held],))
                if take:
                    row_id = conn.execute(
                        """INSERT INTO parse_batches (eastern_date, status, request_count)
                           VALUES (%s, 'submitting', %s) RETURNING id""", (day, len(take))).fetchone()[0]
                    conn.execute("""UPDATE parse_pages SET status = 'submitted', batch_id = %s, held_by_cap = false,
                                   updated_at = now() WHERE id = ANY(%s)""", (row_id, [r[0] for r in take]))
                else:
                    conn.execute("INSERT INTO parse_batches (eastern_date, status) VALUES (%s, 'empty')", (day,))
                    empty_night = True
    if expired_documents:
        notify.notify_batch_failure(
            succeeded_documents=0,
            retry_next_night_documents=0,
            other_failure_documents=expired_documents,
            failed_pages=expired_pages,
            reason=f"HTTP 402 persisted for {s.parse_batch_retry_days} days; released to real time",
        )
    if empty_night:
        with get_pool().connection() as conn:
            pending_documents, pending_pages = _pending_counts(conn)
            stuck_documents, stuck_pages = _stuck_counts(conn)
        if stuck_documents:
            notify.notify_batch_failure(
                succeeded_documents=0, retry_next_night_documents=0,
                other_failure_documents=0, stalled_documents=stuck_documents,
                failed_pages=stuck_pages,
                reason="documents are parked but every page already returned and nothing is "
                       "pending; no later night will batch them",
                pending_documents=pending_documents, pending_pages=pending_pages,
                eastern_date=str(day),
            )
        elif pending_documents or pending_pages:
            notify.notify_batch_night(
                processed_documents=0, processed_pages=0,
                pending_documents=pending_documents, pending_pages=pending_pages,
                eastern_date=str(day),
            )
    if row_id is None:
        return 0
    if held:
        logger.warning("batch %s: %d pages over PARSE_BATCH_MAX_PAGES=%d wait for the next night",
                       day, len(held), s.parse_batch_max_pages)
    try:
        items = _build(take, s.parse_batch_file_transport)
        left = [pid for pid, _ in take[len(items):]]
        if left:
            with get_pool().connection() as conn:
                conn.execute("""UPDATE parse_pages SET status = 'pending', batch_id = NULL, held_by_cap = true,
                                       updated_at = now() WHERE id = ANY(%s)""", (left,))
                conn.execute("UPDATE parse_batches SET request_count = %s WHERE id = %s", (len(items), row_id))
            logger.warning("batch %s: %d pages over the %d-byte batch limit wait for the next night",
                           day, len(left), MAX_BATCH_BYTES)
        created = batch_client.create(s.parse_batch_route, items)
    except Exception as exc:  # noqa: BLE001: a presign, S3 read or POST failure; never retried tonight
        retry_next_night = 0
        other_failures = 0
        failed_pages = 0
        with get_pool().connection() as conn:
            if getattr(exc, "status", None) == 402:
                # Balance not topped up yet: keep the documents waiting for the
                # next night instead of paying double for real-time parsing.
                failed_pages, retry_next_night = _park(conn, row_id, f"submit failed: {exc}", now)
            else:
                failed_pages, other_failures = _unsend(conn, row_id, f"submit failed: {exc}", "abandoned")
        notify.notify_batch_failure(
            succeeded_documents=0,
            retry_next_night_documents=retry_next_night,
            other_failure_documents=other_failures,
            failed_pages=failed_pages,
            reason=f"submit failed: {exc}",
        )
        return 0
    with get_pool().connection() as conn:
        conn.execute("""UPDATE parse_batches SET openrouter_batch_id = %s, status = 'submitted', submitted_at = now()
                        WHERE id = %s""", (created["id"], row_id))
    logger.info("batch %s: submitted %d pages as %s", row_id, len(items), created["id"])
    return len(items)


def release_all() -> int:
    """Kill switch (PARSE_BATCH_ENABLED=false): waiting jobs with no page in a
    batch go back to the claim; the parse stage then parses them in real time.
    Pages already in a batch keep waiting for it; collection continues."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            """UPDATE ingestion_jobs j SET awaiting_batch = false, updated_at = now()
               WHERE j.status = 'queued' AND j.awaiting_batch
                 AND NOT EXISTS (SELECT 1 FROM parse_pages p
                                 WHERE p.document_id = j.document_id AND p.status = 'submitted')
               RETURNING j.document_id""").fetchall()
        ids = [r[0] for r in rows if r[0] is not None]
        if ids:
            # No longer parked for a 402: the kill switch sends them to real time.
            conn.execute("""UPDATE parse_pages SET parked_at = NULL
                            WHERE document_id = ANY(%s) AND status = 'pending'""", (ids,))
    n = len(rows)
    if n:
        logger.warning("batch disabled: %d waiting jobs released to real time", n)
    return n


_last_poll = float("-inf")   # per process: a restarted worker collects at once


def tick(now: datetime | None = None) -> None:
    global _last_poll
    s = get_settings()
    now = now or datetime.now(timezone.utc)
    # Only the submit needs the sonnet backend. Under PARSE_BACKEND=pypdf a job
    # parked for a batch must still be released (the kill switch) and the
    # batches already sent must still be collected.
    if s.parse_batch_enabled and s.parse_backend == "sonnet":
        if submit(now):
            # A batch just submitted is not readable yet: wait a full poll
            # interval before the first collection attempt.
            _last_poll = time.monotonic()
    else:
        release_all()
    if time.monotonic() - _last_poll >= s.parse_batch_poll_minutes * 60:
        _last_poll = time.monotonic()
        collect(now)
