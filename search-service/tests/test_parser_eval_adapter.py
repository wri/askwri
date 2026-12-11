"""Run the actual adapter entry point with only paid API calls replaced."""
import json
from pathlib import Path
import runpy
import sys

import pytest
from pydantic import SecretStr

from app.config import Settings
from tests.test_parse_pages import _pdf
from worker.parsing import batch_client, policy

ADAPTER = Path(__file__).resolve().parents[2] / "evaluation/parser-eval/run_adapter.py"


@pytest.mark.parametrize("failed_submit", [True, False])
def test_batch_attempt_cannot_leave_previous_outputs_for_the_scorer(tmp_path, monkeypatch, failed_submit):
    from app import config

    source = tmp_path / "source-pages"
    source.mkdir()
    (source / "doc--p1.pdf").write_bytes(_pdf("text"))
    (tmp_path / "manifest.json").write_text(json.dumps({
        "documents": [{"id": "doc", "selected_pdf_pages": [1, 2]}]}))
    out = tmp_path / "adapter" / f"sonnet-{policy.POLICY_VERSION}-openrouter-batch"
    out.mkdir(parents=True)
    for name in ("doc--p1.md", "doc--p2.md", "results.json"):
        (out / name).write_text("old successful run")
    settings = Settings(openrouter_api_key=SecretStr("test"), parse_batch_file_transport="inline")

    class SettingsLoader:
        def __call__(self):
            return settings

        def cache_clear(self):
            pass

    monkeypatch.setattr(config, "get_settings", SettingsLoader())
    # run_batch assigns this global; arrange restoration when runpy returns.
    monkeypatch.setattr(batch_client, "get_settings", lambda: settings)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(sys, "argv", [str(ADAPTER), str(tmp_path), "--transport",
                                     "openrouter-batch", "--limit", "1"])

    def create(route, items):
        if failed_submit:
            raise batch_client.BatchAPIError("HTTP 403")
        return {"id": "b1"}

    monkeypatch.setattr(batch_client, "create", create)
    monkeypatch.setattr(batch_client, "get", lambda bid: {"status": "completed"})
    monkeypatch.setattr(batch_client, "results", lambda bid: iter([{
        "custom_id": "p0", "response": {"status_code": 200, "body": {
            "model": "anthropic/claude-sonnet-5.5", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "new output"}], "usage": {}}}}]))
    if failed_submit:
        with pytest.raises(batch_client.BatchAPIError, match="403"):
            runpy.run_path(str(ADAPTER), run_name="__main__")
        assert not (out / "doc--p1.md").exists(), "a failed batch must not score old text"
        assert not (out / "results.json").exists(), "old successful status must not survive"
    else:
        runpy.run_path(str(ADAPTER), run_name="__main__")
        assert (out / "doc--p1.md").read_text() == "new output"
        assert json.loads((out / "results.json").read_text())[0]["status"] == "ok"
    assert not (out / "doc--p2.md").exists(), "--limit must not mix an earlier run into the score"
