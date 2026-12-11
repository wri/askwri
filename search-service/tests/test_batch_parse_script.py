import json

import pytest

from scripts import batch_parse as bp
from worker.parsing import pages, policy


def test_custom_id_round_trips_and_fits_the_api_pattern():
    h = "ab" * 32
    cid = bp.custom_id(h, 123)
    assert len(cid) <= 64 and all(c.isalnum() or c in "-_" for c in cid)
    assert bp.parse_custom_id(cid) == (h[:40], 123)


def test_requests_are_chunked_under_the_batch_limits():
    reqs = [{"custom_id": f"r{i}", "params": {"x": "y" * 1000}} for i in range(50)]
    chunks = bp.chunk_requests(reqs, max_bytes=10_000, max_count=20)
    assert sum(len(c) for c in chunks) == 50
    assert all(len(c) <= 20 for c in chunks)
    assert all(len(json.dumps(c)) <= 10_000 for c in chunks)


def test_request_params_are_the_policy_params():
    req = bp.page_request("ab" * 32, pages.SourcePage(3, b"%PDF-x", 10, False), "claude-sonnet-5-5")
    assert req["params"] == policy.anthropic_params("claude-sonnet-5-5", b"%PDF-x")


def test_assemble_matches_the_worker_stitch_and_validation():
    doc = {"pages": 3, "blank": [2], "layer_chars": {"1": 900, "3": 900}}
    full, bounds, problems = bp.assemble_doc(doc, {1: ("stop", "```\none\n```"), 3: ("stop", "three")})
    assert problems == []
    assert (full, bounds) == pages.stitch({1: "one", 3: "three"})


def test_assemble_refuses_a_document_with_a_bad_or_missing_page():
    doc = {"pages": 2, "blank": [], "layer_chars": {"1": 900, "2": 900}}
    _, _, problems = bp.assemble_doc(doc, {1: ("refusal", "")})
    assert any("page 1" in p for p in problems) and any("page 2" in p for p in problems)


def test_every_step_refuses_a_changed_policy(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"fingerprint": "old", "docs": {}}))
    with pytest.raises(SystemExit, match="policy changed"):
        bp.load_manifest(tmp_path)


def test_submit_refuses_over_budget():
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=40_000, budget_usd=100.0)


def test_submit_refuses_a_non_finite_or_non_positive_budget():
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=10, budget_usd=float("nan"))
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=10, budget_usd=float("inf"))
    with pytest.raises(SystemExit, match="budget"):
        bp.check_budget(pages_to_send=10, budget_usd=-1.0)


def _write_manifest(work, docs=None):
    m = {"fingerprint": policy.fingerprint(), "stamp": bp.stamp_model(),
         "docs": docs or {}, "skipped": []}
    (work / "manifest.json").write_text(json.dumps(m))
    return m


def test_load_manifest_refuses_a_changed_model(tmp_path):
    m = _write_manifest(tmp_path)
    m["stamp"] = "other-model+999"
    (tmp_path / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(SystemExit, match="model changed"):
        bp.load_manifest(tmp_path)
    m["stamp"] = bp.stamp_model()
    (tmp_path / "manifest.json").write_text(json.dumps(m))
    assert bp.load_manifest(tmp_path) == m


def test_retry_refuses_while_a_batch_is_unfetched(tmp_path):
    (tmp_path / "batches.json").write_text(
        json.dumps([{"id": "b1", "count": 3, "fetched": False}]))
    with pytest.raises(SystemExit, match="fetch"):
        bp.cmd_retry(tmp_path, budget_usd=100.0)


def test_retry_tolerates_no_state_file(tmp_path, capsys):
    """No batches.json at all (nothing ever submitted) does not block retry."""
    _write_manifest(tmp_path, {})  # empty plan: nothing to resubmit, no spend
    (tmp_path / "results").mkdir()
    bp.cmd_retry(tmp_path, budget_usd=100.0)
    assert "0 pages to resubmit" in capsys.readouterr().out


def test_assemble_removes_a_stale_text_for_a_now_incomplete_doc(tmp_path):
    h = "cd" * 32
    _write_manifest(tmp_path, {h: {"document_id": "d", "external_id": "ext",
                                   "pages": 1, "blank": [], "layer_chars": {"1": 900}}})
    texts = tmp_path / "texts"
    texts.mkdir()
    (texts / f"{h}.json").write_text(
        json.dumps({"full_text": "stale from a previous run", "page_boundaries": []}))
    bp.cmd_assemble(tmp_path)
    assert not (texts / f"{h}.json").exists()
    inc = json.loads((tmp_path / "incomplete.json").read_text())
    assert inc[0]["content_hash"] == h


# ---------------------------------------------------------------------------
# cmd_load: hermetic via a stub pool, same pattern as test_reingest_all_script
# ---------------------------------------------------------------------------

class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _StubConn:
    """Replays canned rows per execute() call, in order."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.queries = []

    def execute(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))
        return _Rows(self._responses.pop(0) if self._responses else [])

    def transaction(self):
        import contextlib
        return contextlib.nullcontext()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def stub_pool(monkeypatch):
    enqueued = []

    def _install(responses):
        conn = _StubConn(responses)

        class _Pool:
            def connection(self):
                return conn

        import app.db as db
        import worker.queue as queue
        monkeypatch.setattr(db, "get_pool", lambda: _Pool())
        monkeypatch.setattr(queue, "enqueue", lambda c, doc_id: enqueued.append(doc_id))
        return conn, enqueued

    return _install


def _load_work(tmp_path, docs, texts=(), incomplete=None):
    """A WORK dir: manifest + text files (+ optional incomplete.json)."""
    _write_manifest(tmp_path, {h: {"document_id": f"doc-{i}", "external_id": f"ext-{i}",
                                  "pages": 1, "blank": [], "layer_chars": {"1": 900}}
                             for i, h in enumerate(docs)})
    texts_dir = tmp_path / "texts"
    texts_dir.mkdir(exist_ok=True)
    for h in texts:
        (texts_dir / f"{h}.json").write_text(
            json.dumps({"full_text": f"text for {h[:4]}", "page_boundaries": []}))
    if incomplete is not None:
        (tmp_path / "incomplete.json").write_text(
            json.dumps([{"content_hash": h} for h in incomplete]))
    return tmp_path


def test_load_only_queries_hashes_the_manifest_declares(tmp_path, stub_pool, capsys):
    """A text file on disk for a hash not in the manifest is never loaded."""
    h1, stale = "aa" * 32, "bb" * 32
    _load_work(tmp_path, docs=[h1], texts=[h1, stale])
    conn, enqueued = stub_pool([[]])
    bp.cmd_load(tmp_path, apply=False, batch_size=20)
    sql, params = conn.queries[0]
    assert "content_hash = ANY(" in sql
    assert params == ([h1],)          # the stale hash never reaches the query
    assert "0 to load" in capsys.readouterr().out
    assert enqueued == []


def test_load_skips_a_document_listed_in_incomplete(tmp_path, stub_pool, capsys):
    h1, h2 = "aa" * 32, "cc" * 32
    _load_work(tmp_path, docs=[h1, h2], texts=[h1, h2], incomplete=[h1])
    conn, enqueued = stub_pool([[]])
    bp.cmd_load(tmp_path, apply=False, batch_size=20)
    sql, params = conn.queries[0]
    assert params == ([h2],)          # h1 has a text file but is incomplete
    assert "0 to load" in capsys.readouterr().out
    assert enqueued == []


def test_load_rechecks_the_row_inside_the_transaction(tmp_path, stub_pool, capsys):
    """A document whose content_hash changed between the outer SELECT and the
    write is skipped, not written."""
    h1 = "aa" * 32
    doc_id = "11111111-1111-1111-1111-111111111111"
    _load_work(tmp_path, docs=[h1], texts=[h1])
    # outer SELECT, pre-write poll, inner re-SELECT (hash changed), post-write poll
    conn, enqueued = stub_pool([[(doc_id, h1, None, None, None)],
                               [(0,)],
                               [("dd" * 32, "draft")],
                               [(0,)]])
    bp.cmd_load(tmp_path, apply=True, batch_size=20)
    assert not any("INSERT INTO document_texts" in s for s, _ in conn.queries)
    assert enqueued == []
    assert "skipped" in capsys.readouterr().out


def test_load_rechecks_the_row_when_withdrawn(tmp_path, stub_pool):
    h1 = "aa" * 32
    doc_id = "11111111-1111-1111-1111-111111111111"
    _load_work(tmp_path, docs=[h1], texts=[h1])
    conn, enqueued = stub_pool([[(doc_id, h1, None, None, None)],
                               [(0,)],
                               [(h1, "withdrawn")],
                               [(0,)]])
    bp.cmd_load(tmp_path, apply=True, batch_size=20)
    assert not any("INSERT INTO document_texts" in s for s, _ in conn.queries)
    assert enqueued == []


def test_load_waits_for_open_jobs_before_writing(tmp_path, stub_pool, monkeypatch):
    """enqueue() returns an existing queued/running job, so writing while one is
    open could leave stale chunks with no new job: the write must wait."""
    h1 = "aa" * 32
    doc_id = "11111111-1111-1111-1111-111111111111"
    _load_work(tmp_path, docs=[h1], texts=[h1])
    monkeypatch.setattr(bp.time, "sleep", lambda s: None)
    # outer SELECT, pre-write poll (1 open), pre-write poll again (clear),
    # inner re-SELECT, INSERT, post-write poll
    conn, enqueued = stub_pool([[(doc_id, h1, None, None, None)],
                               [(1,)], [(0,)],
                               [(h1, "draft")],
                               [],
                               [(0,)]])
    bp.cmd_load(tmp_path, apply=True, batch_size=20)
    insert_at = next(i for i, (s, _) in enumerate(conn.queries)
                     if "INSERT INTO document_texts" in s)
    polls = [i for i, (s, _) in enumerate(conn.queries)
             if "status IN ('queued','running')" in s]
    assert polls[1] < insert_at < polls[-1]   # written only once the wait cleared
    assert enqueued == [doc_id]


def test_load_skips_only_on_a_full_match_of_backend_model_and_hash(tmp_path, stub_pool, capsys):
    """Right stamps but a different parsed_content_hash is NOT skipped — the
    stored text does not match the manifest bytes."""
    h1 = "aa" * 32
    doc_id = "11111111-1111-1111-1111-111111111111"
    _load_work(tmp_path, docs=[h1], texts=[h1])
    conn, enqueued = stub_pool([[(doc_id, h1, "sonnet", bp.stamp_model(), "ee" * 32)],
                               [(0,)],
                               [(h1, "draft")],
                               [],
                               [(0,)]])
    bp.cmd_load(tmp_path, apply=True, batch_size=20)
    inserts = [p for s, p in conn.queries if "INSERT INTO document_texts" in s]
    assert len(inserts) == 1 and inserts[0][4] == h1
    assert enqueued == [doc_id]


def test_load_skips_a_fully_matching_row(tmp_path, stub_pool, capsys):
    h1 = "aa" * 32
    _load_work(tmp_path, docs=[h1], texts=[h1])
    conn, enqueued = stub_pool([[("doc-x", h1, "sonnet", bp.stamp_model(), h1)]])
    bp.cmd_load(tmp_path, apply=True, batch_size=20)
    assert conn.queries[0][0].startswith("SELECT")   # only the outer SELECT ran
    assert enqueued == []
    assert "0 to load" in capsys.readouterr().out


def test_load_stops_when_a_groups_job_failed(tmp_path, stub_pool, capsys):
    """#563: a job that ended in 'error' is no longer open, so the wait clears;
    the load must stop and name the document, not advance with it stranded."""
    h1, h2 = "aa" * 32, "cc" * 32
    d1 = "11111111-1111-1111-1111-111111111111"
    d2 = "22222222-2222-2222-2222-222222222222"
    _load_work(tmp_path, docs=[h1, h2], texts=[h1, h2])
    # outer SELECT, group 1: pre-write poll, re-SELECT, INSERT, post-write poll,
    # failure check (one failed). Group 2 must never start.
    conn, enqueued = stub_pool([[(d1, h1, None, None, None), (d2, h2, None, None, None)],
                               [(0,)],
                               [(h1, "searchable")],
                               [],
                               [(0,)],
                               [("ext-0", "ThrottlingException: too many tokens")]])
    with pytest.raises(SystemExit) as exc:
        bp.cmd_load(tmp_path, apply=True, batch_size=1)
    msg = str(exc.value)
    assert "ext-0" in msg and "ThrottlingException" in msg
    # the remedy re-uses the loaded text; a --reparse would pay to parse again
    assert "reingest_all --ids …`" in msg and "--ids … --reparse" not in msg
    assert enqueued == [d1]
    failure_check = conn.queries[5]
    assert "status = 'error'" in failure_check[0] and failure_check[1] == ([d1],)


def test_load_continues_when_no_job_failed(tmp_path, stub_pool):
    h1, h2 = "aa" * 32, "cc" * 32
    d1 = "11111111-1111-1111-1111-111111111111"
    d2 = "22222222-2222-2222-2222-222222222222"
    _load_work(tmp_path, docs=[h1, h2], texts=[h1, h2])
    conn, enqueued = stub_pool([[(d1, h1, None, None, None), (d2, h2, None, None, None)],
                               [(0,)], [(h1, "searchable")], [], [(0,)], [],
                               [(0,)], [(h2, "searchable")], [], [(0,)], []])
    bp.cmd_load(tmp_path, apply=True, batch_size=1)
    assert enqueued == [d1, d2]


def test_load_ignores_old_failures_of_documents_it_did_not_load(tmp_path, stub_pool):
    """A document skipped by the in-transaction re-check gets no new job, so its
    latest job may be an old failure this run did not cause: not a stop."""
    h1 = "aa" * 32
    d1 = "11111111-1111-1111-1111-111111111111"
    _load_work(tmp_path, docs=[h1], texts=[h1])
    # outer SELECT, pre-write poll, re-SELECT (hash changed -> skipped),
    # post-write poll, then an old failure the check must never ask about
    conn, enqueued = stub_pool([[(d1, h1, None, None, None)],
                               [(0,)],
                               [("dd" * 32, "searchable")],
                               [(0,)],
                               [("ext-0", "an old failure")]])
    bp.cmd_load(tmp_path, apply=True, batch_size=1)
    assert enqueued == []
    assert not any("status = 'error'" in s for s, _ in conn.queries)


def test_wait_for_open_jobs_ignores_jobs_waiting_for_the_nightly_batch(monkeypatch):
    import contextlib
    from scripts import batch_parse
    sql_seen = []

    class Conn:
        def execute(self, sql, params=None):
            sql_seen.append(sql)

            class R:
                def fetchone(self):
                    return (0,)
            return R()

    import app.db
    monkeypatch.setattr(app.db, "get_pool",
                        lambda: type("P", (), {"connection": lambda self: contextlib.nullcontext(Conn())})())
    batch_parse._wait_for_open_jobs(["d1"], "group 1")
    assert "NOT awaiting_batch" in sql_seen[0]
