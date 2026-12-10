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
