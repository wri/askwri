from datetime import date, datetime, timezone

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import batch

S = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"))


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("now,expected", [
    (utc(2026, 12, 10, 4, 59), date(2026, 12, 9)),    # 23:59 EST
    (utc(2026, 12, 10, 5, 0), date(2026, 12, 10)),    # 00:00 EST
    (utc(2026, 3, 8, 4, 59), date(2026, 3, 7)),       # DST starts 2026-03-08 (EST, UTC-5)
    (utc(2026, 3, 8, 5, 0), date(2026, 3, 8)),
    (utc(2026, 3, 9, 4, 0), date(2026, 3, 9)),        # first EDT midnight: 04:00 UTC
    (utc(2026, 11, 1, 3, 59), date(2026, 10, 31)),    # DST ends 2026-11-01 (EDT, UTC-4)
    (utc(2026, 11, 1, 4, 0), date(2026, 11, 1)),
    (utc(2026, 11, 2, 5, 0), date(2026, 11, 2)),      # first EST midnight after: 05:00 UTC
])
def test_due_date_is_the_eastern_date_across_dst(now, expected):
    assert batch.due_date(now, S) == expected


def test_a_later_submit_time_belongs_to_the_date_it_starts():
    s = Settings(parse_batch_submit_local="01:30")
    assert batch.due_date(utc(2026, 12, 10, 6, 29), s) == date(2026, 12, 9)    # 01:29 EST
    assert batch.due_date(utc(2026, 12, 10, 6, 30), s) == date(2026, 12, 10)   # 01:30 EST


def test_body_reads_both_result_shapes():
    msg = {"model": "claude-sonnet-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": "t"}]}
    assert batch._body({"custom_id": "a", "response": {"status_code": 200, "body": msg}}) == (msg, None)
    assert batch._body({"custom_id": "a", "result": {"type": "succeeded", "message": msg}}) == (msg, None)


@pytest.mark.parametrize("item,problem", [
    (None, "missing from results"),
    ({"custom_id": "a", "error": {"message": "fetch failed"}}, "fetch failed"),
    ({"custom_id": "a", "response": {"status_code": 500, "body": {}}}, "HTTP 500"),
    ({"custom_id": "a", "result": {"type": "expired"}}, "expired"),
    ({"custom_id": "a"}, "unrecognised result item"),
])
def test_body_problems(item, problem):
    assert batch._body(item) == (None, problem)


def test_text_joins_text_blocks_only():
    assert batch._text({"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "a"},
                                    {"type": "text", "text": "b"}]}) == "ab"


@pytest.mark.parametrize("model,ok", [("claude-sonnet-5-5", True), ("claude-sonnet-5-5-20261101", True),
                                      ("anthropic/claude-sonnet-5.5", True),
                                      ("anthropic/claude-sonnet-5.5-20260928", True),
                                      ("claude-sonnet-5", False), (None, False)])
def test_served_ok(model, ok):
    assert batch._served_ok(model, S) is ok


def test_apportion_by_tokens():
    assert batch._apportion(0.03, [100, 200]) == pytest.approx([0.01, 0.02])
    assert batch._apportion(0.02, [0, 0]) == pytest.approx([0.01, 0.01])
    assert batch._apportion(0.02, []) == []


def test_tick_under_pypdf_submits_nothing_but_still_releases_and_collects(monkeypatch):
    """PARSE_BACKEND=pypdf (a documented rollback) must not hide a job parked
    for the nightly batch: the kill switch still releases it and finished
    batches are still collected."""
    monkeypatch.setattr(batch, "get_settings", lambda: Settings(parse_backend="pypdf"))
    monkeypatch.setattr(batch, "submit", lambda now: pytest.fail("must not submit"))
    monkeypatch.setattr(batch, "_last_poll", float("-inf"))
    released, polls = [], []
    monkeypatch.setattr(batch, "release_all", lambda: released.append(True) or 0)
    monkeypatch.setattr(batch, "collect", lambda now: polls.append(now))
    batch.tick()
    assert released == [True], "a parked job must not wait forever under pypdf"
    assert len(polls) == 1, "collection does not depend on the parser backend"


def test_tick_polls_at_most_every_poll_interval(monkeypatch):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_batch_enabled=True)
    monkeypatch.setattr(batch, "get_settings", lambda: s)
    monkeypatch.setattr(batch, "_last_poll", float("-inf"))
    monkeypatch.setattr(batch, "submit", lambda now: 0)
    polls = []
    monkeypatch.setattr(batch, "collect", lambda now: polls.append(now))
    # A polling tick reads the clock twice (compare, then store), so every read of
    # these three ticks is served: poll at 1000 s, not again at 1001 s, poll at
    # 1000 s + parse_batch_poll_minutes * 60.
    due = 1000.0 + s.parse_batch_poll_minutes * 60
    clock = iter([1000.0, 1000.0, 1001.0, due, due])
    monkeypatch.setattr(batch.time, "monotonic", lambda: next(clock))
    batch.tick()
    batch.tick()
    batch.tick()
    assert len(polls) == 2


def test_tick_does_not_poll_a_batch_it_just_submitted(monkeypatch):
    """A batch submitted this tick is not readable yet: the first collection
    attempt must wait a full poll interval, not run in the same tick."""
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_batch_enabled=True)
    monkeypatch.setattr(batch, "get_settings", lambda: s)
    monkeypatch.setattr(batch, "_last_poll", float("-inf"))
    monkeypatch.setattr(batch, "submit", lambda now: 3)      # pages sent
    polls = []
    monkeypatch.setattr(batch, "collect", lambda now: polls.append(now))
    monkeypatch.setattr(batch.time, "monotonic", lambda: 1000.0)
    batch.tick()
    assert polls == [], "a just-submitted batch must not be polled in the same tick"
    assert batch._last_poll == 1000.0


def test_not_readable_yet_is_a_503_with_that_detail():
    from worker.parsing.batch_client import BatchAPIError
    assert batch._not_readable_yet(
        BatchAPIError("HTTP 503: Batch job batch-x was just accepted and is not readable yet.", status=503))
    assert not batch._not_readable_yet(BatchAPIError("HTTP 503: unavailable", status=503))
    assert not batch._not_readable_yet(BatchAPIError("HTTP 502: bad gateway", status=502))
    assert not batch._not_readable_yet(ConnectionError("reset"))


def test_run_tick_survives_a_batch_failure(monkeypatch):
    from worker import main
    monkeypatch.setattr(main, "_embed_sweep_tick", lambda: None)
    monkeypatch.setattr(main, "get_settings", lambda: Settings(reclassify_poll_first=False))
    monkeypatch.setattr(main.queue, "reap_stale_jobs", lambda conn, minutes: [])
    monkeypatch.setattr(main, "get_pool", lambda: type("P", (), {"connection": lambda self: __import__("contextlib").nullcontext(None)})())
    monkeypatch.setattr(main.intake_s3, "sweep", lambda: False)
    monkeypatch.setattr(main, "process_one_job", lambda: False)
    monkeypatch.setattr(main.batch, "tick", lambda: (_ for _ in ()).throw(RuntimeError("openrouter down")))
    assert main.run_tick() is False


def test_busy_reclassification_does_not_skip_parse_batch_maintenance(monkeypatch):
    from worker import main
    polls = []
    monkeypatch.setattr(main, "get_settings", lambda: Settings(reclassify_poll_first=True))
    monkeypatch.setattr(main, "_embed_sweep_tick", lambda: None)
    monkeypatch.setattr(main, "process_reclassify_batch", lambda n: True)
    monkeypatch.setattr(main.batch, "tick", lambda: polls.append("collected/released"))
    monkeypatch.setattr(main, "process_one_job", lambda: pytest.fail("reclassify keeps ingestion priority"))
    for _ in range(3):
        assert main.run_tick() is True
    assert len(polls) == 3, "30h recovery and the kill switch must run even while reclassifying"
