import pytest

from app.config import get_settings
from worker.parsing import pagefiles


@pytest.fixture
def local(tmp_path, monkeypatch):
    # setenv(""), not delenv: pydantic's env_file still supplies
    # DOCUMENTS_S3_BUCKET from a local .env.local, so delenv would leave the
    # S3 branch active and these local-path tests would hit S3.
    monkeypatch.setenv("DOCUMENTS_S3_BUCKET", "")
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
    # A distinctive lifetime, so a hard-coded 172800 (also the default) fails.
    monkeypatch.setenv("PARSE_PAGE_URL_TTL_S", "1234")
    get_settings.cache_clear()
    monkeypatch.setattr(pagefiles, "_s3", lambda: FakeS3())
    key = pagefiles.key_for("h", 2)
    pagefiles.put(key, b"x")
    assert pagefiles.get(key) == b"%PDF-s3"
    assert pagefiles.url(key) == "https://signed"
    pagefiles.delete([key])
    assert calls == [("put", "bkt", key), ("url", "get_object", key, 1234), ("del", 1)]
    get_settings.cache_clear()
