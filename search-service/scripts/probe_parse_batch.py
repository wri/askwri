"""Probe OpenRouter batch and the page ladder before building on them (spec 5.4).

Every subcommand prints one JSON object to record in
docs/research/<date>-parse-batch-probe.md. The key comes from the environment
(OPENROUTER_API_KEY); use scripts/with-worker-key.sh, never paste a key.

  batch-submit  --pdf PAGE.pdf --url PRESIGNED_URL   two items: url + inline base64
  batch-status  --id BATCH_ID                        status, request counts, usage
  batch-results --id BATCH_ID                        each item's body shape and fields
  length        --pdf DOC.pdf --page N               real-time call: finish, tokens, repetition
  oversized     --pdf DOC.pdf --page N               page bytes, rendered JPEG size, a parse of the image

Spend: batch-submit = 2 pages; length/oversized = 1 page each (up to 64k output tokens).
"""
import argparse
import base64
import collections
import json
import sys

import requests

from app.config import get_settings
from worker.parsing import pages, policy, render

BATCHES = "https://openrouter.ai/api/v1/batches"
CHAT = "https://openrouter.ai/api/v1/chat/completions"


def repetition(text: str) -> float:
    """Share of the last 200 non-empty lines that repeat an earlier line in that window."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][-200:]
    if not lines:
        return 0.0
    counts = collections.Counter(lines)
    return sum(c - 1 for c in counts.values()) / len(lines)


def item(custom_id: str, source: dict, kind: str = "document") -> dict:
    return {"custom_id": custom_id, "body": {
        "max_tokens": policy.MAX_TOKENS,
        "output_config": {"effort": policy.EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": kind, "source": source},
            {"type": "text", "text": policy.PROMPT}]}]}}


def batch_body(route: str, items: list) -> dict:
    # Order matters: OpenRouter rejects routing fields after `requests`.
    return {"endpoint": "/v1/messages", "model": route, "provider": policy.PROVIDER,
            "completion_window": "24h", "requests": items}


def _headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().openrouter_api_key.get_secret_value()}"}


def _page(path: str, number: int) -> pages.SourcePage:
    if number < 1:
        raise SystemExit(f"--page is 1-based, got {number}")
    with open(path, "rb") as f:
        return pages.split_pages(f.read())[number - 1]


def _summarize_body(body: dict) -> dict:
    """Shape of a result body without its text: keys, model, stop reason, usage."""
    content = body.get("content") or []
    text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return {"keys": sorted(body), "model": body.get("model"), "stop_reason": body.get("stop_reason"),
            "usage": body.get("usage"), "text_chars": len(text), "text_head": text[:200]}


def cmd_batch_submit(a) -> dict:
    with open(a.pdf, "rb") as f:
        pdf = f.read()
    inline = {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(pdf).decode()}
    items = [item("probe-url", {"type": "url", "url": a.url}), item("probe-inline", inline)]
    r = requests.post(BATCHES, headers=_headers(),
                      json=batch_body(get_settings().parse_batch_route, items), timeout=120)
    return {"http": r.status_code, "body": r.json() if r.content else None}


def cmd_batch_status(a) -> dict:
    r = requests.get(f"{BATCHES}/{a.id}", headers=_headers(), timeout=60)
    body = r.json()
    body.pop("results", None)
    return {"http": r.status_code, "body": body}


def cmd_batch_results(a) -> dict:
    r = requests.get(f"{BATCHES}/{a.id}/results", headers=_headers(), timeout=120)
    raw = r.json()
    data = raw if isinstance(raw, list) else raw.get("data", [])
    out = []
    for it in data:
        resp = it.get("response") or {}
        out.append({"custom_id": it.get("custom_id"), "item_keys": sorted(it),
                    "status_code": resp.get("status_code"), "error": it.get("error"),
                    "body": _summarize_body(resp.get("body") or {})})
    return {"http": r.status_code, "envelope_keys": sorted(raw) if isinstance(raw, dict) else "list",
            "items": out}


def _chat(body: dict, timeout: float) -> dict:
    r = requests.post(CHAT, headers=_headers(), json=body, timeout=timeout)
    b = r.json()
    choice = (b.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    usage = b.get("usage") or {}
    return {"http": r.status_code, "model": b.get("model"), "provider": b.get("provider"),
            "finish": choice.get("native_finish_reason") or choice.get("finish_reason"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            "cost": usage.get("cost"), "text_chars": len(text),
            "repetition": round(repetition(text), 3), "text_tail": text[-400:]}


def cmd_length(a) -> dict:
    p = _page(a.pdf, a.page)
    route = get_settings().parse_openrouter_model
    return {"page": a.page, "layer_chars": p.layer_chars,
            "at_24k": _chat(policy.openrouter_body(route, p.pdf), 300),
            "at_retry_budget": _chat(policy.openrouter_body(route, p.pdf, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS),
                                     policy.LENGTH_RETRY_TIMEOUT_S) if a.retry else None}


def cmd_oversized(a) -> dict:
    p = _page(a.pdf, a.page)
    img = render.render(p.pdf)
    route = get_settings().parse_openrouter_model
    return {"page": a.page, "page_pdf_bytes": len(p.pdf), "layer_chars": p.layer_chars,
            "jpeg_bytes": len(img), "parse": _chat(policy.openrouter_image_body(route, img), 300)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("batch-submit"); s.add_argument("--pdf", required=True); s.add_argument("--url", required=True)
    s = sub.add_parser("batch-status"); s.add_argument("--id", required=True)
    s = sub.add_parser("batch-results"); s.add_argument("--id", required=True)
    s = sub.add_parser("length"); s.add_argument("--pdf", required=True); s.add_argument("--page", type=int, required=True)
    s.add_argument("--retry", action="store_true", help="also try the larger retry budget")
    s = sub.add_parser("oversized"); s.add_argument("--pdf", required=True); s.add_argument("--page", type=int, required=True)
    a = ap.parse_args(argv)
    fn = {"batch-submit": cmd_batch_submit, "batch-status": cmd_batch_status,
          "batch-results": cmd_batch_results, "length": cmd_length, "oversized": cmd_oversized}[a.cmd]
    json.dump(fn(a), sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
