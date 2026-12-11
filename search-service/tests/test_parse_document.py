import contextlib
import logging
import uuid

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, ladder, openrouter, pagefiles, pages, store
from worker.parsing.ladder import PageOutcome
from worker.parsing.pages import SourcePage

DOC = {"id": uuid.uuid4(), "content_hash": "h"}


def _settings(**kw):
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), **kw)


class FakeStore:
    def __init__(self):
        self.rows = {}

    def load(self, conn, document_id, content_hash):
        return sorted(self.rows.values(), key=lambda r: r.page_number)

    def insert_split(self, conn, document_id, content_hash, new):
        have = {r.page_number for r in self.rows.values()}
        for p in new:
            if p.page_number not in have:
                rid = uuid.uuid4()
                self.rows[rid] = store.PageRow(rid, p.page_number, "pending", p.s3_key, p.layer_chars,
                                               p.oversized, None, None, None, 0, None, None, None, None, [])

    def save(self, conn, row_id, o):
        r = self.rows[row_id]
        r.status, r.method, r.text, r.finish, r.flags = o.status, o.method, o.text, o.finish, o.flags

    def delete_for_documents(self, conn, document_ids, statuses):
        for k in [k for k, r in self.rows.items() if r.status in statuses]:
            del self.rows[k]
        return 1

    def set(self, page_number, **kw):
        r = next(r for r in self.rows.values() if r.page_number == page_number)
        for k, v in kw.items():
            setattr(r, k, v)


@pytest.fixture
def env(monkeypatch):
    fs, files, seen = FakeStore(), {}, []
    monkeypatch.setattr(document, "get_settings", lambda: _settings(parse_batch_enabled=True))
    monkeypatch.setattr(document, "_conn", lambda: contextlib.nullcontext(None))
    for name in ("load", "insert_split", "save", "delete_for_documents"):
        monkeypatch.setattr(store, name, getattr(fs, name))
    monkeypatch.setattr(pagefiles, "put", lambda k, d: files.__setitem__(k, d))
    monkeypatch.setattr(pagefiles, "get", lambda k: files[k])
    monkeypatch.setattr(pages, "iter_pages", lambda c: iter([
        SourcePage(1, b"p1", 900, False), SourcePage(2, b"p2", 0, True), SourcePage(3, b"p3", 900, False)]))

    def resolve(settings, page, first=None):
        seen.append((page.number, first))
        return PageOutcome("done", "pdf", f"text {page.number}", "stop", 1, 0.01)
    monkeypatch.setattr(ladder, "resolve", resolve)
    return fs, files, seen


def run(mode="immediate", loader=lambda: b"%PDF-"):
    return document.parse_with_pages(DOC, mode, loader)


def test_immediate_splits_skips_blanks_parses_and_stitches(env):
    fs, files, seen = env
    got = run()
    assert sorted(n for n, _ in seen) == [1, 3]
    assert got.full_text == "text 1\n\ntext 3"
    assert [b["page"] for b in got.boundaries] == [1, 3]
    assert got.notes == {}


def test_nightly_with_batch_on_defers_after_splitting(env):
    fs, files, seen = env
    assert run("nightly") == document.DEFERRED
    assert len(fs.rows) == 2 and seen == [] and len(files) == 2


def test_nightly_with_batch_off_parses_now(env, monkeypatch):
    monkeypatch.setattr(document, "get_settings", lambda: _settings())
    assert run("nightly").full_text == "text 1\n\ntext 3"


def test_a_submitted_page_defers_even_in_immediate_mode(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="submitted")
    assert run("immediate") == document.DEFERRED and seen == []


def test_only_oversized_pending_pages_do_not_defer(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="done", text="t1", method="pdf")
    fs.set(3, oversized=True)
    got = run("nightly")
    assert [n for n, _ in seen] == [3] and got.full_text == "t1\n\ntext 3"


def test_returned_rows_pass_their_batch_reply_to_the_ladder(env):
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="returned", text="batch text", finish="stop", attempts=1, cost=0.004)
    fs.set(3, status="returned", text=None, finish=None, attempts=2)
    run("nightly")
    firsts = dict(seen)
    assert firsts[1].text == "batch text" and firsts[1].cost == 0.004
    assert firsts[3] is None


def test_finished_rows_are_not_parsed_again_and_the_file_is_not_reloaded(env):
    fs, files, seen = env
    run()
    seen.clear()
    assert run(loader=lambda: pytest.fail("must not download")).full_text == "text 1\n\ntext 3"
    assert seen == []


def test_no_file_returns_none(env):
    assert run(loader=lambda: None) is None


@pytest.mark.parametrize("state", ["pending", "submitted", "returned", "done"])
def test_force_reparse_preserves_an_unfinished_parse_but_restarts_finished_text(env, monkeypatch, state):
    """The stage runs again after collect; FORCE_REPARSE must not erase that work."""
    from worker import queue
    from worker.stages import parse

    fs, files, seen = env
    run("nightly")
    for r in fs.rows.values():
        r.status, r.text, r.finish = state, "batch text", "stop"
    original_ids = set(fs.rows)
    settings = _settings(force_reparse=True, parse_batch_enabled=True)
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(parse, "get_settings", lambda: settings)

    class Conn:
        def execute(self, sql, params=None):
            return self

        def fetchone(self):
            return [None] * len(parse._EXTRACT_FIELDS)

    pool = type("Pool", (), {"connection": lambda self: contextlib.nullcontext(Conn())})()
    monkeypatch.setattr(parse, "get_pool", lambda: pool)
    monkeypatch.setattr(parse, "fetch_document", lambda c, d: {**DOC, "external_id": "test"})
    monkeypatch.setattr(parse, "_cached_parse", lambda c, d: None)
    monkeypatch.setattr(queue, "parse_mode_for", lambda c, d: "nightly")
    monkeypatch.setattr(parse, "_load_pdf_bytes", lambda d: b"pdf")
    monkeypatch.setattr(parse, "_office_vocabulary", lambda c: set())
    monkeypatch.setattr(parse, "_extract_metadata_llm", lambda *a: {})
    monkeypatch.setattr(pagefiles, "delete", lambda keys: None)

    result = parse.run(DOC["id"])
    if state == "done":
        assert result == document.DEFERRED
        assert set(fs.rows).isdisjoint(original_ids), "a completed parse must still be forced afresh"
    else:
        assert set(fs.rows) == original_ids, "a resumed parse must retain its paid and pending pages"
        assert result == (None if state == "returned" else document.DEFERRED)
        if state == "returned":
            assert all(first.text == "batch text" for _, first in seen)


def test_force_reparse_replaces_the_finished_pages_of_a_mixed_document(env, monkeypatch):
    """A forced reparse keeps pending work but must not re-stitch old-policy text
    for the pages that already finished (here: page 1 done, page 3 pending)."""
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="done", text="old text", method="pdf")
    monkeypatch.setattr(document, "get_settings", lambda: _settings(force_reparse=True))

    got = run("immediate")
    assert [n for n, _ in seen] == [1, 3]
    assert got.full_text == "text 1\n\ntext 3", "the done page must be parsed afresh, not re-stitched"


def test_force_reparse_keeps_the_paid_pages_of_a_mixed_document(env, monkeypatch):
    """submitted/returned pages are paid for: they survive and are not re-sent."""
    fs, files, seen = env
    run("nightly")
    fs.set(1, status="done", text="old text", method="pdf")
    fs.set(3, status="returned", text="batch text", finish="stop", attempts=1, cost=0.004)
    monkeypatch.setattr(document, "get_settings", lambda: _settings(force_reparse=True))

    assert run("immediate").full_text == "text 1\n\ntext 3"
    firsts = dict(seen)
    assert sorted(firsts) == [1, 3] and firsts[1] is None and firsts[3].text == "batch text"


def test_notes_list_image_fallback_and_low_quality_pages(env, monkeypatch):
    outs = {1: PageOutcome("done", "image", "a", "stop", 3, 0.0, flags=["low_quality"]),
            3: PageOutcome("fallback", "text_layer", "b", "refusal", 2, 0.0, flags=["fallback"])}
    monkeypatch.setattr(ladder, "resolve", lambda st, p, first=None: outs[p.number])
    assert run().notes == {"image": [1], "low_quality": [1], "fallback": [3]}


def test_a_fatal_page_keeps_the_finished_ones_and_raises(env, monkeypatch, caplog):
    fs, files, seen = env
    # One worker thread: pages run in order, so page 1 finishes before page 3 fails.
    monkeypatch.setattr(document, "get_settings", lambda: _settings(parse_concurrency=1))

    def resolve(settings, page, first=None):
        if page.number == 3:
            e = openrouter.FatalParseError("page 3: OpenRouter HTTP 402: credits")
            e.cost = 0.02
            raise e
        return PageOutcome("done", "pdf", "one", "stop", 1, 0.01)
    monkeypatch.setattr(ladder, "resolve", resolve)
    with caplog.at_level(logging.INFO, logger="worker.parsing.document"):
        with pytest.raises(openrouter.FatalParseError, match="402"):
            run()
    assert {r.page_number: r.status for r in fs.rows.values()} == {1: "done", 3: "pending"}
    assert "billed $0.0300" in caplog.text


def test_page_keys_are_returned_for_cleanup(env):
    fs, files, seen = env
    assert sorted(run().page_keys) == sorted(files)
