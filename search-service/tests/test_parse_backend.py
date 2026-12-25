"""parse_backend is validated at startup; the pypdf backend is the text-layer parser.

Contract: _parse_pdf(content) -> (full_text, page_boundaries), boundaries
[{"page": N, "end_pos": P}] with the ORIGINAL document's page numbers. The
sonnet backend no longer dispatches from _parse_pdf: it goes page by page
through worker.parsing.document.parse_with_pages (_parse_sonnet).
"""
import pytest
from pydantic import ValidationError

from app.config import Settings, get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_parse_backend_defaults_to_pypdf(monkeypatch):
    monkeypatch.delenv("PARSE_BACKEND", raising=False)
    # _env_file=None: a local .env.local may pin PARSE_BACKEND=sonnet; this
    # asserts the shipped DEFAULT, not the local pin.
    assert Settings(_env_file=None).parse_backend == "pypdf"


def test_unknown_backend_is_rejected_at_startup():
    # A retired or misspelled backend must stop the worker, not fall through
    # to pypdf (the pre-2026-12 behaviour the migration runbook warned about).
    with pytest.raises(ValidationError):
        Settings(parse_backend="mistral")


def test_sonnet_goes_through_the_page_pipeline(monkeypatch):
    from worker.parsing import document
    from worker.stages import parse
    seen = []
    monkeypatch.setattr(document, "parse_with_pages",
                        lambda doc, mode, load: seen.append((doc["id"], mode)) or "deferred")
    assert parse._parse_sonnet({"id": "d1"}, "nightly") == "deferred"
    assert seen == [("d1", "nightly")]


def test_pypdf_branch_untouched_by_default(monkeypatch):
    from worker.stages import parse
    monkeypatch.delenv("PARSE_BACKEND", raising=False)
    called = {}
    monkeypatch.setattr(parse, "_parse_pdf_pypdf", lambda c: called.setdefault("pypdf", ("t", [])))
    parse._parse_pdf(b"%PDF-")
    assert "pypdf" in called


def test_stamp_names_model_and_policy_version(monkeypatch):
    from worker.parsing.policy import POLICY_VERSION
    from worker.stages import parse
    monkeypatch.setenv("PARSE_BACKEND", "sonnet")
    assert parse._parse_model(get_settings()) == f"claude-sonnet-5-5+{POLICY_VERSION}"
    monkeypatch.setenv("PARSE_BACKEND", "pypdf")
    get_settings.cache_clear()
    assert parse._parse_model(get_settings()) == ""


def test_metadata_model_call_releases_the_parse_connection(monkeypatch):
    import contextlib
    from worker import queue
    from worker.stages import parse

    held, observed, writes = [], [], []

    class Conn:
        rowcount = 1

        def execute(self, sql, params=None):
            writes.append((sql, params))
            return self

        def fetchone(self):
            return [None] * len(parse._EXTRACT_FIELDS)

        def fetchall(self):
            return []

        def transaction(self):
            return contextlib.nullcontext()

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            held.append(True)
            try:
                yield Conn()
            finally:
                held.pop()

    doc = {"id": "d", "external_id": "ext", "content_hash": "h"}
    monkeypatch.setattr(parse, "get_pool", Pool)
    monkeypatch.setattr(parse, "fetch_document", lambda c, d: doc)
    monkeypatch.setattr(parse, "_cached_parse", lambda c, d: ("cached text", [], "sonnet", "m"))
    monkeypatch.setattr(queue, "parse_mode_for", lambda c, d: "immediate")

    def extract(*args):
        observed.append(len(held))
        return {"title": "Extracted title"}

    monkeypatch.setattr(parse, "_extract_metadata_llm", extract)
    assert parse.run("d") is None
    assert any(params == ("Extracted title", "d") for _, params in writes)
    assert observed == [0], "metadata extraction must not hold a pooled connection"
