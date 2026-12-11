"""worker.parsing.store against the parse_pages table (migration 1797000000000)."""
import os
import subprocess
import uuid

import psycopg
import pytest

from tests.conftest import _check_db_required

_check_db_required()
pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set")

_SUPERDB_URL = "postgresql://askwri:password@localhost:5432/postgres"
_TEST_DB = "askwri_parse_store_test"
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
        loaded = store.load(conn, d, "h")[0]
    assert row[:5] == ("fallback", "text_layer", "layer", "refusal", 2)
    assert float(row[5]) == pytest.approx(0.03) and row[6] == "refusal"
    assert row[7:] == (1, 2, 3, None, ["fallback"])
    assert loaded.reasoning_tokens == 3 and loaded.output_tokens == 2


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


def test_other_hashes_are_not_loaded_and_delete_reaches_only_the_named_statuses(db):
    with psycopg.connect(db) as conn:
        d = _doc(conn)
        _split(conn, d, 3)
        store.insert_split(conn, d, "other", [store.NewPage(1, "x", 0, False)])
        assert len(store.load(conn, d, "h")) == 3
        rows = store.load(conn, d, "h")
        conn.execute("UPDATE parse_pages SET status='done' WHERE id=%s", (rows[0].id,))
        conn.execute("UPDATE parse_pages SET status='returned' WHERE id=%s", (rows[1].id,))
        # A forced reparse drops the finished pages and keeps the paid ones.
        assert store.delete_for_documents(conn, [d], ("done", "fallback")) == 1
        assert [r.status for r in store.load(conn, d, "h")] == ["returned", "pending"]
        assert store.delete_for_documents(conn, [d], ("done", "fallback", "returned", "pending")) == 3
        assert store.load(conn, d, "h") == []
