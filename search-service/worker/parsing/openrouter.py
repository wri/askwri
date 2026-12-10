"""One page request through OpenRouter, pinned to Anthropic's first-party endpoint.

  transient (408/409/429/5xx, network, a 200 with a non-JSON body): back off
    (honouring Retry-After) and retry, up to settings.parse_page_attempts; then
    TransientParseError.
  fatal (any other non-200; a response served by another model or provider):
    FatalParseError at once. Retrying a bad key or an empty credit balance
    repeats the failure, and a page from another model breaks consistency.
  A 200 comes back as an Attempt whatever its finish. Whether a truncated,
    refused or empty page can be stored is the ladder's decision (ladder.py).
Both errors carry `cost`, the billed spend they did not return text for.
"""
import logging
import random
import time
from dataclasses import dataclass

import requests

logger = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_BACKOFF_S = 60.0
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "refusal"}


@dataclass
class Attempt:
    text: str
    finish: str            # stop | length | refusal | <other upstream value>
    cost: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None


class FatalParseError(RuntimeError):
    cost = 0.0


class TransientParseError(RuntimeError):
    cost = 0.0


class _Retryable(Exception):
    def __init__(self, reason: str, retry_after: str | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


def _error_detail(r) -> str:
    """The upstream's own error message, capped at 200 chars. Never r.text:
    a raw body can carry page content or an echoed credential into logs and
    persisted job errors."""
    try:
        err = r.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        return msg[:200] if isinstance(msg, str) else ""
    except Exception:
        return ""


def _auth_header(settings) -> str:
    # Never an f-string on the SecretStr itself: that renders '**********'.
    return f"Bearer {settings.openrouter_api_key.get_secret_value()}"


def _backoff(attempt: int, retry_after: str | None) -> None:
    try:
        delay = float(retry_after) if retry_after else 2 ** attempt + random.random()
    except ValueError:
        delay = 2 ** attempt + random.random()
    time.sleep(min(delay, MAX_BACKOFF_S))


def _call(settings, body: dict, timeout: float) -> Attempt:
    r = requests.post(API, headers={"Authorization": _auth_header(settings)}, json=body, timeout=timeout)
    if r.status_code in RETRYABLE_STATUS:
        raise _Retryable(f"HTTP {r.status_code}", r.headers.get("Retry-After"))
    if r.status_code != 200:
        detail = _error_detail(r)
        raise FatalParseError(f"OpenRouter HTTP {r.status_code}: {detail}" if detail
                              else f"OpenRouter HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as exc:   # requests' JSONDecodeError is a ValueError
        raise _Retryable("HTTP 200 with a non-JSON body") from exc
    usage = data.get("usage") or {}
    # Read the billed cost before the checks below: a response served by the
    # wrong model or provider was still billed.
    billed = float(usage.get("cost") or 0.0)
    served = data.get("model") or ""
    if served != settings.parse_openrouter_model:
        err = FatalParseError(f"OpenRouter served {served!r}, not {settings.parse_openrouter_model!r}")
        err.cost = billed
        raise err
    if (data.get("provider") or "").lower() != "anthropic":
        err = FatalParseError(f"served by provider {data.get('provider')!r}, not Anthropic")
        err.cost = billed
        raise err
    choice = (data.get("choices") or [{}])[0]
    native = choice.get("native_finish_reason")
    finish = FINISH.get(native, native) if native else (choice.get("finish_reason") or "unknown")
    return Attempt(text=(choice.get("message") or {}).get("content") or "", finish=finish, cost=billed,
                   input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                   reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))


def request(settings, body: dict, timeout: float | None = None) -> Attempt:
    """One logical request. Raises TransientParseError or FatalParseError."""
    attempts, last = settings.parse_page_attempts, "no attempt made"
    for attempt in range(1, attempts + 1):
        retry_after = None
        try:
            return _call(settings, body, timeout or settings.parse_page_timeout_s)
        except _Retryable as exc:
            last, retry_after = str(exc), exc.retry_after
        except requests.RequestException as exc:
            last = type(exc).__name__
        if attempt < attempts:   # no backoff after the last attempt
            _backoff(attempt, retry_after)
    raise TransientParseError(f"{last} after {attempts} attempts")


# --- temporary, removed in Task C8 (worker/parsing/document.py still uses it) ---
class PageError(RuntimeError):   # removed in Task C8
    cost = 0.0


def parse_page(settings, page):   # removed in Task C8
    from worker.parsing import policy
    a = request(settings, policy.openrouter_body(settings.parse_openrouter_model, page.pdf))
    return a.text, a.cost
