"""Nightly OpenRouter batch for parse pages (spec 5).

tick(), once per worker loop (worker/main.py):
  submit     once per Eastern date (due_date), when PARSE_BATCH_ENABLED
  release    when disabled (kill switch): waiting jobs with nothing in a batch
             go back to the claim and parse in real time
  collect    every parse_batch_poll_minutes: finished batches -> pages
             'returned'; batches older than parse_batch_stale_hours (including
             a row a crash left 'submitting') -> their pages to real time

One night is one batch. Pages past PARSE_BATCH_MAX_PAGES or MAX_BATCH_BYTES
wait for the next night, first in line (held_by_cap). Anything that goes wrong
with a batch or one of its items sends the pages to real time, never to another
night.

The collector only stores replies (status 'returned'). The parse stage's
ladder finalizes them, so a batch page and a real-time page are finished by
the same code (spec 4.2).

awaiting_batch (spec 3.1): only queue.defer sets it. This module clears it
(_release, _to_real_time, release_all), and so does an admin 'Re-ingest now'.
A 'submitted' page is never sent again while its batch could still return it.
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

LOCK_KEY = 7_041_215_001               # pg advisory lock: one submitter at a time
MAX_BATCH_BYTES = 190 * 1024 * 1024    # OpenRouter accepts 200 MB per batch


def due_date(now: datetime, settings) -> date:
    """The Eastern date whose batch is due at `now`. Shifting back by the
    submit time means a 01:30 submit belongs to the date it starts on, and a
    worker that was down at midnight catches up on its first loop."""
    local = now.astimezone(ZoneInfo(settings.parse_batch_timezone))
    h, m = (int(x) for x in settings.parse_batch_submit_local.split(":"))
    return (local - timedelta(hours=h, minutes=m)).date()


def _body(item):
    """(message, None) for a successful item, else (None, problem). Both result
    shapes are read: the OpenAI-style response/body and Anthropic's
    result/message. Keep the one the probe observed (Task B2) if you like;
    reading both costs nothing."""
    if item is None:
        return None, "missing from results"
    if item.get("error"):
        err = item["error"]
        return None, (err.get("message") if isinstance(err, dict) else str(err)) or "error"
    resp = item.get("response")
    if isinstance(resp, dict):
        if resp.get("status_code", 200) != 200:
            return None, f"HTTP {resp.get('status_code')}"
        return resp.get("body") or {}, None
    res = item.get("result")
    if isinstance(res, dict):
        if res.get("type") != "succeeded":
            return None, res.get("type") or "failed"
        return res.get("message") or {}, None
    return None, "unrecognised result item"


def _text(message: dict) -> str:
    return "".join(c.get("text", "") for c in message.get("content") or []
                   if isinstance(c, dict) and c.get("type") == "text")


def _served_ok(model, settings) -> bool:
    """The batch reply came from the pinned model: the OpenRouter slug (dated or
    not; the batch object reports the dated one) or the Anthropic id with an
    optional date suffix."""
    if not model:
        return False
    return (model == settings.parse_openrouter_model or model == settings.parse_model
            or model.startswith(settings.parse_model + "-")
            or model.startswith(settings.parse_openrouter_model + "-"))


def _tokens(message: dict) -> int:
    u = message.get("usage") or {}
    return (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)


def _apportion(billed: float, weights: list) -> list:
    """The batch's billed cost spread over its pages by token count."""
    if not weights:
        return []
    total = sum(weights)
    if total <= 0:
        return [billed / len(weights)] * len(weights)
    return [billed * w / total for w in weights]
