"""OpenRouter Batch API (POST/GET https://openrouter.ai/api/v1/batches).

Every failure (rejection, network error, timeout, 408/429/5xx, unreadable
body) is a BatchAPIError. batch.submit treats them all alike and sends the
pages to real time. A create that timed out but did succeed costs those pages
twice; that is accepted in exchange for having no reconciliation step.

The result envelope and cursor names follow the probe (Task B2):
{"data": [...], "has_more": bool, "next_cursor": str|null, "object": "list"},
paged with `?limit=&cursor=<next_cursor>`. A bare list is accepted too.
"""
import requests

from app.config import get_settings
from worker.parsing import policy
from worker.parsing.openrouter import _auth_header, _error_detail

API = "https://openrouter.ai/api/v1/batches"
TERMINAL = {"completed", "ended", "failed", "expired", "cancelled"}


class BatchAPIError(RuntimeError):
    """A batch call that did not succeed. `status` is the HTTP status when the
    upstream answered (None for a network error or an unreadable body), so a
    caller can tell a 402 (balance not topped up yet) from a broken batch."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _call(method: str, url: str, **kw):
    try:
        r = requests.request(method, url, headers={"Authorization": _auth_header(get_settings())}, **kw)
    except requests.RequestException as exc:
        raise BatchAPIError(type(exc).__name__) from exc
    if r.status_code >= 400:
        detail = _error_detail(r)
        raise BatchAPIError(f"HTTP {r.status_code}: {detail}" if detail else f"HTTP {r.status_code}",
                            status=r.status_code)
    try:
        return r.json()
    except ValueError as exc:
        raise BatchAPIError(f"HTTP {r.status_code} with a non-JSON body") from exc


def body(route: str, items: list) -> dict:
    # OpenRouter rejects routing fields that come after `requests`: keep this order.
    return {"endpoint": "/v1/messages", "model": route, "provider": policy.PROVIDER,
            "completion_window": "24h", "requests": items}


def create(route: str, items: list) -> dict:
    return _call("POST", API, json=body(route, items), timeout=300)


def get(batch_id: str) -> dict:
    return _call("GET", f"{API}/{batch_id}", timeout=60)


def results(batch_id: str):
    """Every result item, across pages, in whatever order OpenRouter returns them.

    The cursor decides when to stop, not the page's payload: an empty page with a
    cursor still has more behind it, and a page that claims more with no cursor
    cannot be followed (raise rather than hand back a truncated set).
    """
    cursor = None
    while True:
        b = _call("GET", f"{API}/{batch_id}/results",
                  params={"cursor": cursor} if cursor else None, timeout=120)
        if not isinstance(b, dict):
            yield from b
            return
        yield from b.get("data", [])
        cursor = b.get("next_cursor")
        if b.get("has_more") and not cursor:
            raise BatchAPIError("results page has_more with no next_cursor; the rest is unreachable")
        if not cursor:
            return
