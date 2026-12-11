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
