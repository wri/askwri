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
