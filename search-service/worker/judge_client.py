"""OpenRouter Decisions API transport for the metadata judge.

POST https://openrouter.ai/api/alpha/decisions on the WRI key the parser uses
(settings.openrouter_api_key). The endpoint is labelled alpha, so the envelope
is checked strictly here — the model that answered must be the pinned one —
while `answers` are validated by worker.judge.parse_answers. Anything
unexpected is a JudgeError (no verdict), never a guess. Retryable
(429/5xx/network): one retry after 2s. Anything else is fatal for this call: a
bad key or an exhausted budget repeats on retry.
"""
import time

import requests

from app.config import get_settings
from worker.judge import JudgeError, JudgeUnavailable
from worker.parsing.openrouter import _auth_header, _error_detail

API = "https://openrouter.ai/api/alpha/decisions"
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def _served_ok(served, model: str) -> bool:
    # OpenRouter may report the dated build (typesafe/jev-1.14-20261014) but never
    # a sibling id: the calibrated threshold is tied to this exact model.
    if not isinstance(served, str):
        return False
    if served == model:
        return True
    suffix = served[len(model) + 1:] if served.startswith(model + "-") else ""
    return suffix.isdigit() and len(suffix) == 8


def ask(state, questions: dict, model: str | None = None) -> dict:
    """One Decisions call. Returns the response body; raises JudgeError."""
    settings = get_settings()
    if not settings.openrouter_api_key.get_secret_value():
        raise JudgeUnavailable("OPENROUTER_API_KEY not set")
    model = model or settings.judge_model
    payload = {"model": model, "state": state, "questions": questions}
    last = "no attempt made"
    for attempt in range(2):
        try:
            r = requests.post(API, headers={"Authorization": _auth_header(settings)},
                              json=payload, timeout=settings.judge_timeout_s)
        except requests.RequestException as exc:
            last = f"network error: {type(exc).__name__}"
        else:
            if r.status_code == 200:
                break
            detail = _error_detail(r)
            last = f"OpenRouter HTTP {r.status_code}" + (f": {detail}" if detail else "")
            if r.status_code not in RETRYABLE_STATUS:
                raise JudgeError(last)
        if attempt == 0:
            time.sleep(2)
    else:
        raise JudgeError(last)
    try:
        body = r.json()
    except ValueError as exc:
        raise JudgeError("HTTP 200 with a non-JSON body") from exc
    if not isinstance(body, dict):
        raise JudgeError("HTTP 200 with a non-object body")
    if not _served_ok(body.get("model"), model):
        raise JudgeError(f"OpenRouter served {body.get('model')!r}, not {model!r}")
    return body
