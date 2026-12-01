"""parse_backend is validated at startup and dispatches to the right parser.

Contract: _parse_pdf(content) -> (full_text, page_boundaries), boundaries
[{"page": N, "end_pos": P}] with the ORIGINAL document's page numbers.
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
    assert get_settings().parse_backend == "pypdf"


def test_unknown_backend_is_rejected_at_startup():
    # A retired or misspelled backend must stop the worker, not fall through
    # to pypdf (the pre-2026-12 behaviour the migration runbook warned about).
    with pytest.raises(ValidationError):
        Settings(parse_backend="mistral")


def test_sonnet_branch_dispatches_to_the_policy_parser(monkeypatch):
    from worker.stages import parse
    monkeypatch.setenv("PARSE_BACKEND", "sonnet")
    monkeypatch.setattr("worker.parsing.document.parse_document",
                        lambda content: ("page one", [{"page": 1, "end_pos": 8}]))
    assert parse._parse_pdf(b"%PDF-") == ("page one", [{"page": 1, "end_pos": 8}])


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
