"""One page through OpenRouter, pinned to Anthropic's first-party endpoint.

  retryable (408/409/429/5xx, network): back off (honouring Retry-After), retry
  page problem (truncated, refused, empty on a page with text): retry
  fatal (other 4xx; a different model or provider served it): stop the
    document now. Retrying a bad key or an exhausted budget repeats the failure,
    and a page from another model would break corpus consistency.
"""
import logging
import random
import time

import requests

from worker.parsing import policy
from worker.parsing.pages import SourcePage

logger = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_BACKOFF_S = 60.0
_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}


class FatalParseError(RuntimeError):
    """Retrying cannot help; stop the whole document. Carries the billed cost of
    the attempts already paid for, so a failure does not hide spend."""

    cost = 0.0


class PageError(RuntimeError):
    """A page still failed after all its attempts."""

    cost = 0.0   # billed before the failure: a page can fail after a paid attempt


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


def _call(settings, page: SourcePage) -> tuple[str, str, float]:
    """One request -> (raw text, finish, cost). Raises _Retryable or FatalParseError."""
    r = requests.post(API, headers={"Authorization": _auth_header(settings)},
                      json=policy.openrouter_body(settings.parse_openrouter_model, page.pdf),
                      timeout=settings.parse_page_timeout_s)
    if r.status_code in RETRYABLE_STATUS:
        raise _Retryable(f"HTTP {r.status_code}", r.headers.get("Retry-After"))
    if r.status_code != 200:
        detail = _error_detail(r)
        raise FatalParseError(f"OpenRouter HTTP {r.status_code}: {detail}" if detail
                              else f"OpenRouter HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError as exc:   # requests' JSONDecodeError is a ValueError
        raise _Retryable("HTTP 200 with a non-JSON body") from exc
    served = body.get("model") or ""
    # Read the billed cost before the checks below: a response served by the wrong
    # model or provider was still billed, and the document total must see it.
    billed = float((body.get("usage") or {}).get("cost") or 0.0)
    if served != settings.parse_openrouter_model:
        err = FatalParseError(f"OpenRouter served {served!r}, not {settings.parse_openrouter_model!r}")
        err.cost = billed
        raise err
    if (body.get("provider") or "").lower() != "anthropic":
        err = FatalParseError(f"page served by provider {body.get('provider')!r}, not Anthropic")
        err.cost = billed
        raise err
    choice = (body.get("choices") or [{}])[0]
    native = choice.get("native_finish_reason")
    finish = _FINISH.get(native, native) if native else (choice.get("finish_reason") or "unknown")
    text = (choice.get("message") or {}).get("content") or ""
    return text, finish, billed


def parse_page(settings, page: SourcePage) -> tuple[str, float]:
    """-> (normalized text, billed cost). Raises PageError or FatalParseError."""
    last, cost, html_retried = "no attempt made", 0.0, False
    attempts = settings.parse_page_attempts
    for attempt in range(1, attempts + 1):
        try:
            raw, finish, c = _call(settings, page)
        except _Retryable as exc:
            last = str(exc)
            if attempt < attempts:   # no backoff after the last attempt
                _backoff(attempt, exc.retry_after)
            continue
        except FatalParseError as exc:
            wrapped = FatalParseError(f"page {page.number}: {exc}")
            wrapped.cost = cost + getattr(exc, "cost", 0.0)
            raise wrapped from exc
        except requests.RequestException as exc:
            last = type(exc).__name__
            if attempt < attempts:
                _backoff(attempt, None)
            continue
        cost += c
        text = policy.normalize(raw)
        problem = policy.page_problem(text, finish, page.layer_chars)
        if problem:
            last = problem
            continue
        if policy.has_html_table(text) and not html_retried and attempt < attempts:
            html_retried, last = True, "HTML table"
            continue
        if policy.has_html_table(text):
            logger.warning("page %d: HTML table kept after one retry", page.number)
        return text, cost
    err = PageError(f"page {page.number}: {last} after {attempts} attempts")
    err.cost = cost
    raise err
