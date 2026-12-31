"""worker/parsing/batch.py against a scratch database, with OpenRouter faked."""
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from pydantic import SecretStr

from tests.conftest import _check_db_required
from worker.parsing.batch_client import results as _real_results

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
        self.created, self.batches, self.items, self.fail = [], {}, {}, None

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


@pytest.fixture
def env(db, monkeypatch):
    # Restore the pre-test DATABASE_URL and settings on teardown: leaving them
    # pointed at the scratch DB that module teardown drops breaks later
    # @requires_db tests (test_pg_store).
    orig_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = db
    from app.config import Settings, get_settings
    get_settings.cache_clear()
    import app.db as _db
    _db._pool = None
    with psycopg.connect(db) as conn:
        conn.execute("TRUNCATE parse_batches, parse_pages, ingestion_jobs, documents CASCADE")
    from worker.parsing import batch, batch_client, pagefiles
    fake = FakeOpenRouter()
    for name in ("create", "get", "results"):
        monkeypatch.setattr(batch_client, name, getattr(fake, name))
    monkeypatch.setattr(pagefiles, "url", lambda key: f"https://s3.example/{key}")
    monkeypatch.setattr(pagefiles, "get", lambda key: b"%PDF-" + key.encode())
    settings = {"value": Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"),
                                  parse_batch_enabled=True)}
    monkeypatch.setattr(batch, "get_settings", lambda: settings["value"])
    monkeypatch.setattr(batch, "_last_poll", float("-inf"), raising=False)   # collect (D7) polls on a clock

    def configure(**kw):
        settings["value"] = Settings(openrouter_api_key=SecretStr("k"),
                                     **{"parse_backend": "sonnet", "parse_batch_enabled": True, **kw})
    yield batch, fake, configure, db
    if _db._pool is not None:
        _db._pool.close()
    _db._pool = None
    if orig_db_url is not None:
        os.environ["DATABASE_URL"] = orig_db_url
    else:
        os.environ.pop("DATABASE_URL", None)
    get_settings.cache_clear()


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
    configure(parse_batch_file_transport="url")   # not the default; the inline shape is pinned below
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


def test_a_quiet_night_with_nothing_pending_is_silent(env, monkeypatch):
    """An empty night with no backlog reports nothing: there is nothing to say."""
    batch, fake, configure, db = env
    nights = []
    monkeypatch.setattr(batch.notify, "notify_batch_night", lambda **kw: nights.append(kw))
    configure(parse_batch_max_pages=1)
    seed(db, 1)
    batch.submit(NIGHT)                       # the only page is sent
    batch.submit(NIGHT + timedelta(days=1))   # nothing left: an empty night
    assert q(db, "SELECT status FROM parse_batches ORDER BY eastern_date") == [
        ("submitted",), ("empty",)]
    assert nights == []


def test_an_empty_night_while_documents_wait_on_returned_pages_alerts(env, monkeypatch):
    """The stuck case: a night finds no pending pages because every page is
    already 'returned' but the job is still parked. Nothing will ever pick
    those up, so the empty night must alert instead of going silent."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1), ok_item(p2)])
    batch.collect(NIGHT + timedelta(hours=2))
    # Force the parked state the collector should never leave behind.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE ingestion_jobs SET awaiting_batch = true WHERE document_id = %s", (d,))
    batch.submit(NIGHT + timedelta(days=1))   # no pending pages: an empty night
    assert q(db, "SELECT status FROM parse_batches ORDER BY eastern_date") == [
        ("collected",), ("empty",)]
    assert len(notices) == 1
    assert notices[0]["stalled_documents"] == 1
    assert notices[0].get("retrying_documents", 0) == 0
    assert notices[0]["failed_pages"] == 2
    assert "no later night will batch them" in notices[0]["reason"]


def test_stalled_counts_ignore_old_content_hash_and_withdrawn_documents(env, monkeypatch):
    """Parse-page rows survive a re-upload. An old batch's 'returned' rows must
    not make a fresh job look stalled, and a withdrawn document must not be
    reported as stuck."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1), ok_item(p2)])
    batch.collect(NIGHT + timedelta(hours=2))
    # Re-upload: new content hash, fresh pending pages, job parked again.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE documents SET content_hash = 'h2' WHERE id = %s", (d,))
        conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key)
                        VALUES (%s, 'h2', 1, %s), (%s, 'h2', 2, %s)""",
                     (d, f"pages/{d}/new1.pdf", d, f"pages/{d}/new2.pdf"))
        conn.execute("UPDATE ingestion_jobs SET awaiting_batch = true WHERE document_id = %s", (d,))
    # The old 'returned' rows are not the current content: not stalled.
    with psycopg.connect(db) as conn:
        assert batch._stuck_counts(conn) == (0, 0)
    # Withdraw the document: its returned rows must not be reported as stuck.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE documents SET status = 'withdrawn' WHERE id = %s", (d,))
        assert batch._stuck_counts(conn) == (0, 0)


def test_a_collected_batch_reports_processed_and_pending(env, monkeypatch):
    batch, fake, configure, db = env
    nights = []
    monkeypatch.setattr(batch.notify, "notify_batch_night", lambda **kw: nights.append(kw))
    configure(parse_batch_max_pages=2)
    d = seed(db, 3)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)[:2]
    finish_batch(fake, "or-1", [ok_item(p1), ok_item(p2)])
    batch.collect(NIGHT + timedelta(hours=2))
    assert nights == [{"processed_documents": 1, "processed_pages": 2,
                       "pending_documents": 1, "pending_pages": 1,
                       "eastern_date": "2026-12-11"}]


def test_a_just_accepted_batch_is_not_an_error_while_it_is_fresh(env, monkeypatch):
    """OpenRouter answers 503 'not readable yet' for a batch it just accepted.
    Within the grace window that is not a collection error: no error recorded,
    no alert, pages stay submitted."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    from worker.parsing.batch_client import BatchAPIError
    d = seed(db, 2)
    batch.submit(NIGHT)
    # submit() stamps submitted_at with the real clock; pin it to NIGHT so the
    # grace window is measured from a known time.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET submitted_at = %s", (NIGHT,))
    monkeypatch.setattr(batch.batch_client, "get", lambda bid: (_ for _ in ()).throw(
        BatchAPIError("HTTP 503: Batch job batch-x was just accepted and is not readable yet.",
                      status=503)))
    batch.collect(NIGHT + timedelta(minutes=1))
    assert notices == []
    assert q(db, "SELECT error FROM parse_batches") == [(None,)]
    assert page_states(db, d) == ["submitted", "submitted"]
    # Past the grace window the same 503 is a real error and alerts once.
    batch.collect(NIGHT + timedelta(minutes=30))
    assert len(notices) == 1
    assert notices[0]["retrying_documents"] == 1
    assert q(db, "SELECT error FROM parse_batches")[0][0].startswith("collection error: BatchAPIError")


def test_a_second_submitter_is_a_noop_while_the_lock_is_held(env):
    batch, fake, configure, db = env
    seed(db, 2)
    with psycopg.connect(db) as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (batch.LOCK_KEY,))
        assert batch.submit(NIGHT) == 0
    assert fake.created == [] and q(db, "SELECT count(*) FROM parse_batches") == [(0,)]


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


@pytest.mark.parametrize("error", ["HTTP 400: bad", "ReadTimeout"])
def test_a_failed_submit_sends_its_documents_to_real_time(env, error):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError(error)
    d = seed(db, 2)
    batch.submit(NIGHT)
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]


def test_a_402_parks_the_documents_for_the_next_night(env, monkeypatch):
    """A 402 is a balance that has not been topped up yet, not a broken batch:
    the pages go back to pending and the documents stay waiting (nightly), so
    the next night's submit retries them instead of paying double in real time."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402: This batch is estimated to cost $69.58, which exceeds "
                              "your available balance of $38.02.", status=402)
    d = seed(db, 2)
    assert batch.submit(NIGHT) == 0
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", True, "nightly")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]
    assert notices == [{
        "succeeded_documents": 0,
        "retry_next_night_documents": 1,
        "other_failure_documents": 0,
        "failed_pages": 2,
        "reason": f"submit failed: {fake.fail}",
    }]
    # The next night retries the same pages (the row closed, so tonight does not).
    fake.fail = None
    assert batch.submit(NIGHT + timedelta(days=1)) == 2
    assert page_states(db, d) == ["submitted", "submitted"]


def test_a_402_does_not_retry_the_same_night(env):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402: credits", status=402)
    d = seed(db, 1)
    batch.submit(NIGHT)
    assert batch.submit(NIGHT + timedelta(hours=3)) == 0
    assert len(fake.created) == 0
    assert job(db, d) == ("queued", True, "nightly")


def test_a_402_that_keeps_failing_eventually_releases_to_real_time(env, monkeypatch):
    """Consecutive nightly 402s: each retry refreshes updated_at, so the
    fallback must measure from the FIRST park (parked_at), not the last
    attempt. No manual backdating: the real flow must reach the cutoff."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    configure(parse_batch_retry_days=3)
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402: credits", status=402)
    d = seed(db, 2)
    # Night 0: parked. Nights 1-2: still 402, still parked (updated_at moves).
    for night in range(3):
        assert batch.submit(NIGHT + timedelta(days=night)) == 0
        assert job(db, d) == ("queued", True, "nightly")
    notices.clear()
    # Night 3: parked_at is now 3 days old -> released to real time.
    assert batch.submit(NIGHT + timedelta(days=3)) == 0
    assert job(db, d) == ("queued", False, "immediate")
    assert notices == [{
        "succeeded_documents": 0,
        "retry_next_night_documents": 0,
        "other_failure_documents": 1,
        "failed_pages": 2,
        "reason": "HTTP 402 persisted for 3 days; released to real time",
    }]


def test_a_402_without_detail_is_also_released_after_retry_days(env, monkeypatch):
    """batch_client formats a 402 with no error detail as 'HTTP 402' (no
    colon). Those pages must expire too, not only the 'HTTP 402: ...' form."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    configure(parse_batch_retry_days=3)
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402", status=402)
    d = seed(db, 2)
    for night in range(3):
        assert batch.submit(NIGHT + timedelta(days=night)) == 0
    notices.clear()
    assert batch.submit(NIGHT + timedelta(days=3)) == 0
    assert job(db, d) == ("queued", False, "immediate")
    assert notices[0]["reason"] == "HTTP 402 persisted for 3 days; released to real time"


def test_an_old_402_on_a_previous_content_hash_does_not_release_new_content(env, monkeypatch):
    """A re-upload keeps the old content_hash's rows. An old 402 on those must
    not switch the new content's job to real time before it has had any
    nightly attempts."""
    batch, fake, configure, db = env
    configure(parse_batch_retry_days=3)
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402: credits", status=402)
    d = seed(db, 2)
    batch.submit(NIGHT)
    # Re-upload: the document now has a new content hash and fresh pages.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE documents SET content_hash = 'h2' WHERE id = %s", (d,))
        conn.execute("""INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key)
                        VALUES (%s, 'h2', 1, %s), (%s, 'h2', 2, %s)""",
                     (d, f"pages/{d}/new1.pdf", d, f"pages/{d}/new2.pdf"))
    # The old rows are 4 days old, but the new content's pages are not parked.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_pages SET parked_at = %s WHERE content_hash = 'h'",
                     (NIGHT - timedelta(days=4),))
    fake.fail = None
    assert batch.submit(NIGHT + timedelta(days=1)) == 2
    assert job(db, d) == ("queued", True, "nightly")
    assert [r[0] for r in q(db, """SELECT status FROM parse_pages
                                   WHERE document_id=%s AND content_hash='h2'
                                   ORDER BY page_number""", d)] == ["submitted", "submitted"]


def test_a_withdrawn_document_is_not_released_by_the_402_expiry(env, monkeypatch):
    """A withdrawn document must not be switched to real time by the 402
    expiry: _to_real_time clears awaiting_batch, which would make
    _close_orphans skip it and leave the withdrawn document's job claimable."""
    batch, fake, configure, db = env
    configure(parse_batch_retry_days=3)
    from worker.parsing.batch_client import BatchAPIError
    fake.fail = BatchAPIError("HTTP 402: credits", status=402)
    d = seed(db, 2)
    batch.submit(NIGHT)
    # Withdraw the document while its pages are parked.
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE documents SET status = 'withdrawn' WHERE id = %s", (d,))
        conn.execute("UPDATE parse_pages SET parked_at = %s WHERE document_id = %s",
                     (NIGHT - timedelta(days=4), d))
    fake.fail = None
    batch.submit(NIGHT + timedelta(days=1))
    # The orphan close must have run: job done, pages dropped, not real time.
    assert job(db, d)[0] == "done"
    assert page_states(db, d) == []


def test_a_page_file_that_cannot_be_read_abandons_the_night(env, monkeypatch):
    batch, fake, configure, db = env
    configure(parse_batch_file_transport="inline")
    from worker.parsing import pagefiles
    monkeypatch.setattr(pagefiles, "get", lambda key: (_ for _ in ()).throw(OSError("no such key")))
    d = seed(db, 1)
    batch.submit(NIGHT)
    assert fake.created == [] and job(db, d)[2] == "immediate"
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]


def test_the_byte_limit_holds_the_rest_for_the_next_night(env, monkeypatch):
    batch, fake, configure, db = env
    configure(parse_batch_file_transport="inline")
    monkeypatch.setattr(batch, "MAX_BATCH_BYTES", 3000)
    d = seed(db, 3)
    assert batch.submit(NIGHT) == 2
    assert len(fake.created) == 1 and len(fake.created[0][1]) == 2
    assert q(db, "SELECT request_count FROM parse_batches") == [(2,)]
    assert page_states(db, d) == ["submitted", "submitted", "pending"]
    assert q(db, "SELECT held_by_cap FROM parse_pages WHERE document_id=%s AND page_number=3", d) == [(True,)]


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


def test_reasoning_tokens_from_the_batch_reply_are_recorded(env):
    batch, fake, configure, db = env
    d = seed(db, 1)
    batch.submit(NIGHT)
    (p1,) = page_ids(db, d)
    m = msg()
    m["usage"]["output_tokens_details"] = {"thinking_tokens": 42}
    finish_batch(fake, "or-1", [ok_item(p1, m)])
    batch.collect(NIGHT + timedelta(hours=2))
    assert q(db, "SELECT reasoning_tokens FROM parse_pages WHERE id=%s", p1) == [(42,)]


def test_a_truncated_or_refused_reply_is_stored_for_the_ladder(env):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1, msg("half", stop="max_tokens")), ok_item(p2, msg("", stop="refusal"))])
    batch.collect(NIGHT + timedelta(hours=2))
    assert [r[0] for r in q(db, "SELECT finish FROM parse_pages WHERE document_id=%s ORDER BY page_number", d)] \
        == ["length", "refusal"]
    assert q(db, "SELECT text FROM parse_pages WHERE id=%s", p1) == [("half",)]


@pytest.mark.parametrize("bad", [
    lambda p: {"custom_id": str(p), "error": {"message": "fetch failed"}},
    lambda p: ok_item(p, msg("x", model="some-other-model")),   # never stored as text
    None,                                                       # missing from the results
])
def test_a_failed_item_goes_straight_to_real_time(env, bad, monkeypatch):
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    d = seed(db, 2)
    batch.submit(NIGHT)
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [ok_item(p1)] + ([bad(p2)] if bad else []))
    batch.collect(NIGHT + timedelta(hours=2))
    row = q(db, "SELECT status, text, finish, error FROM parse_pages WHERE id=%s", p2)[0]
    # 'returned' with no text: the ladder parses it in real time on the next claim.
    assert row[0] == "returned" and row[1] is None and row[2] is None and row[3].startswith("batch: ")
    assert job(db, d)[1] is False
    assert len(notices) == 1
    assert notices[0]["succeeded_documents"] == 0
    assert notices[0]["other_failure_documents"] == 1
    assert notices[0]["retry_next_night_documents"] == 0
    assert notices[0]["failed_pages"] == 1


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
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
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
    assert len(notices) == 1
    # A fresh-batch poll error leaves every page in the batch: reported as
    # still-retrying, not as documents re-routed to another recovery path.
    assert notices[0]["retrying_documents"] == 1
    assert notices[0]["other_failure_documents"] == 0
    assert notices[0]["failed_pages"] == 1
    assert q(db, "SELECT error FROM parse_batches WHERE openrouter_batch_id='or-1'") == [
        ("collection error: RuntimeError: boom",)]
    # The same error on the next poll is recorded but not re-notified.
    batch.collect(NIGHT + timedelta(days=1, hours=2, minutes=1))
    assert len(notices) == 1


def test_a_flapping_collection_error_alerts_once(env, monkeypatch):
    """An outage whose messages alternate (HTTP 502, then ConnectionError, then
    HTTP 503) is one error kind: it must not re-alert on every poll."""
    batch, fake, configure, db = env
    notices = []
    monkeypatch.setattr(batch.notify, "notify_batch_failure", lambda **kw: notices.append(kw))
    d = seed(db, 1)
    batch.submit(NIGHT)
    from worker.parsing.batch_client import BatchAPIError
    errors = [BatchAPIError("HTTP 502: bad gateway"), ConnectionError("reset"),
              BatchAPIError("HTTP 503: unavailable")]
    for i, err in enumerate(errors):
        monkeypatch.setattr(batch.batch_client, "get",
                            lambda bid, e=err: (_ for _ in ()).throw(e))
        batch.collect(NIGHT + timedelta(hours=2, minutes=i))
    assert len(notices) == 1
    assert notices[0]["retrying_documents"] == 1
    assert page_states(db, d) == ["submitted"]


def test_collect_survives_a_failing_error_recording(env, monkeypatch):
    """Recording the collection error is best-effort: a DB failure there must
    not escape collect and stop the remaining batches being checked."""
    batch, fake, configure, db = env
    a = seed(db, 1)
    batch.submit(NIGHT)
    b = seed(db, 1)
    batch.submit(NIGHT + timedelta(days=1))
    finish_batch(fake, "or-2", [ok_item(page_ids(db, b)[0])])
    real_get = fake.get
    monkeypatch.setattr(batch.batch_client, "get",
                        lambda bid: (_ for _ in ()).throw(RuntimeError("boom")) if bid == "or-1" else real_get(bid))
    monkeypatch.setattr(batch, "_record_collection_error",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db down")))
    batch.collect(NIGHT + timedelta(days=1, hours=2))
    # The second batch was still collected despite the bookkeeping failure.
    assert page_states(db, a) == ["submitted"] and page_states(db, b) == ["returned"]


def test_a_row_a_crash_left_submitting_goes_to_real_time_after_30_hours(env, monkeypatch):
    batch, fake, configure, db = env
    d = seed(db, 2)
    # The crash: the claim committed, the process died before the POST.
    monkeypatch.setattr(batch, "_build", lambda take, transport: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        batch.submit(NIGHT)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET created_at = %s", (NIGHT,))
    batch.collect(NIGHT + timedelta(hours=29))
    assert q(db, "SELECT status FROM parse_batches") == [("submitting",)]
    batch.collect(NIGHT + timedelta(hours=31))
    assert q(db, "SELECT status FROM parse_batches") == [("orphaned",)]
    assert page_states(db, d) == ["pending", "pending"] and job(db, d)[2] == "immediate"


def test_kill_switch_releases_waiting_jobs_but_not_pages_in_a_batch(env):
    batch, fake, configure, db = env
    in_batch = seed(db, 1)
    batch.submit(NIGHT)
    waiting = seed(db, 1)
    configure(parse_batch_enabled=False)
    batch._last_poll = float("inf")                         # not due for a poll: this tick is the kill switch
    batch.tick(NIGHT + timedelta(days=1))
    assert len(fake.created) == 1                           # nothing new submitted
    assert job(db, waiting)[1] is False                     # parses in real time on the next claim
    assert job(db, in_batch)[1] is True                     # still waits for its batch
    p, = page_ids(db, in_batch)
    finish_batch(fake, "or-1", [ok_item(p)])
    batch._last_poll = float("-inf")                        # the env fixture restores it
    batch.tick(NIGHT + timedelta(days=1, hours=1))          # collection continues while switched off
    assert page_states(db, in_batch) == ["returned"] and job(db, in_batch)[1] is False


def test_a_pypdf_rollback_releases_a_parked_job_and_still_collects(env):
    """PARSE_BACKEND=pypdf: nothing is submitted, but a job already parked for
    the nightly batch is released and a finished batch is still collected."""
    batch, fake, configure, db = env
    in_batch = seed(db, 1)
    batch.submit(NIGHT)
    parked = seed(db, 1)
    configure(parse_backend="pypdf")
    batch._last_poll = float("inf")                         # not due for a poll: this tick is the kill switch
    batch.tick(NIGHT + timedelta(hours=1))
    assert len(fake.created) == 1                           # nothing new submitted
    assert job(db, parked)[1] is False                      # parses in real time on the next claim
    finish_batch(fake, "or-1", [ok_item(page_ids(db, in_batch)[0])])
    batch._last_poll = float("-inf")
    batch.tick(NIGHT + timedelta(hours=2))
    assert page_states(db, in_batch) == ["returned"]


def test_tick_submits_then_collects(env):
    batch, fake, configure, db = env
    d = seed(db, 1)
    batch.tick(NIGHT)
    assert len(fake.created) == 1
    finish_batch(fake, "or-1", [ok_item(page_ids(db, d)[0])])
    batch._last_poll = float("-inf")
    batch.tick(NIGHT + timedelta(hours=1))
    assert page_states(db, d) == ["returned"]


def test_a_terminal_batch_whose_results_cannot_be_read_is_abandoned_once_stale(env, monkeypatch):
    batch, fake, configure, db = env
    from worker.parsing.batch_client import BatchAPIError
    d = seed(db, 2)
    batch.submit(NIGHT)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET submitted_at = %s", (NIGHT,))
    finish_batch(fake, "or-1", [])
    monkeypatch.setattr(batch.batch_client, "results",
                        lambda bid: (_ for _ in ()).throw(BatchAPIError("HTTP 502: boom")))
    batch.collect(NIGHT + timedelta(hours=31))
    # A terminal batch with unreadable results must not hold its pages forever.
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]


def test_a_result_body_that_is_not_an_object_abandons_a_stale_batch(env):
    """An item whose body is a JSON list raises inside _apply (it calls .get on
    it). That must land in the same handler as an unreadable results call, or
    the pages stay 'submitted' forever."""
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET submitted_at = %s", (NIGHT,))
    p1, p2 = page_ids(db, d)
    finish_batch(fake, "or-1", [{"custom_id": str(p1), "response": {"status_code": 200, "body": ["not-an-object"]}},
                                ok_item(p2)])
    batch.collect(NIGHT + timedelta(hours=31))
    assert "submitted" not in page_states(db, d)
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]


def test_release_with_no_documents_is_a_noop(env):
    """A document deleted under an open batch leaves _release an empty list."""
    batch, fake, configure, db = env
    with psycopg.connect(db) as conn:
        assert batch._release(conn, []) == 0

def test_immediate_switch_releases_cap_held_pages_after_inflight_batch_returns(env):
    batch, fake, configure, db = env
    configure(parse_batch_max_pages=1)
    d = seed(db, 2)
    batch.submit(NIGHT)
    from worker import queue
    with psycopg.connect(db) as conn:
        j = queue.enqueue(conn, d, parse_mode="immediate")
    assert queue.claim_job()[0] == j
    assert queue.defer(j) is True  # must wait for the already-paid page
    finish_batch(fake, "or-1", [ok_item(page_ids(db, d)[0])])
    batch.collect(NIGHT + timedelta(hours=2))
    assert page_states(db, d) == ["returned", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert queue.claim_job()[0] == j

def test_a_nightly_job_with_cap_held_pages_stays_parked(env):
    """The same shape, still nightly: page 2 waits for the next night."""
    batch, fake, configure, db = env
    configure(parse_batch_max_pages=1)
    d = seed(db, 2)
    batch.submit(NIGHT)
    from worker import queue
    finish_batch(fake, "or-1", [ok_item(page_ids(db, d)[0])])
    batch.collect(NIGHT + timedelta(hours=2))
    assert page_states(db, d) == ["returned", "pending"]
    assert job(db, d) == ("queued", True, "nightly")
    assert queue.claim_job() is None


@pytest.mark.parametrize("broken", ["an item that is not an object", "data: null"])
def test_a_malformed_results_body_abandons_a_stale_terminal_batch(env, monkeypatch, broken):
    batch, fake, configure, db = env
    d = seed(db, 2)
    batch.submit(NIGHT)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE parse_batches SET submitted_at = %s", (NIGHT,))
    if broken == "an item that is not an object":
        finish_batch(fake, "or-1", ["not-an-object"])          # AttributeError on item.get
    else:
        finish_batch(fake, "or-1", [])
        # The real results() does no shape validation: {"data": null} is a TypeError.
        monkeypatch.setattr(batch.batch_client, "results", _real_results)
        monkeypatch.setattr(batch.batch_client, "_call", lambda *a, **kw: {"data": None})
    batch.collect(NIGHT + timedelta(hours=31))
    assert page_states(db, d) == ["pending", "pending"]
    assert job(db, d) == ("queued", False, "immediate")
    assert q(db, "SELECT status FROM parse_batches") == [("abandoned",)]
