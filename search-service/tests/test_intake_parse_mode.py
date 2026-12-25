import contextlib
import uuid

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
    # **kw: app.s3_client passes aws_access_key_id/secret when S3_* is set
    # (local MinIO), so a name-only stub breaks under a local .env.local.
    monkeypatch.setattr(boto3, "client", lambda name, **kw: FakeS3(metadata))
    monkeypatch.setattr(intake_s3, "get_settings", lambda: Settings(documents_s3_bucket="b"))
    monkeypatch.setattr(intake_s3, "get_pool",
                        lambda: type("P", (), {"connection": lambda self: contextlib.nullcontext(None)})())
    monkeypatch.setattr(intake_s3, "_register",
                        lambda conn, filename, content, parse_mode="nightly": seen.append(parse_mode) or "new")
    assert intake_s3._sweep_s3() is True
    assert seen == [mode]


def _duplicate_conn(doc_id, audit):
    """A connection whose dedup lookup finds doc_id; audit collects the rows."""
    class R:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class Conn:
        def execute(self, sql, params=None):
            if "content_hash = %s" in sql:
                return R((doc_id, "ext-a"))
            if "INSERT INTO audit_log" in sql:
                audit.append(params[0].obj)
            return R(None)

    return Conn()


def test_a_duplicate_upload_with_parse_now_switches_its_open_job(monkeypatch):
    """'Parse now' on an already-ingested PDF must not be swallowed by the dedup."""
    doc_id, calls, audit = uuid.uuid4(), [], []
    monkeypatch.setattr(intake_s3.queue, "enqueue",
                        lambda conn, d, parse_mode="nightly": calls.append((d, parse_mode)))

    assert intake_s3._register(_duplicate_conn(doc_id, audit), "a.pdf", b"%PDF",
                               parse_mode="immediate") == "duplicate"
    assert calls == [(doc_id, "immediate")]
    assert audit[0]["result"] == "duplicate_skipped" and audit[0]["parse_mode"] == "immediate"


def test_a_duplicate_upload_without_parse_now_enqueues_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(intake_s3.queue, "enqueue", lambda *a, **kw: calls.append(a))

    assert intake_s3._register(_duplicate_conn(uuid.uuid4(), []), "a.pdf", b"%PDF") == "duplicate"
    assert calls == []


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
