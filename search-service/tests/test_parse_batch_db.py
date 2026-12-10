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
