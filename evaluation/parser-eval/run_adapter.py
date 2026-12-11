"""Run the PRODUCTION parse policy over a parser-eval page set.

Unlike run_openrouter.py (which reproduces the evaluation), this imports
search-service/worker/parsing, so prompt, budget, effort, routing pin,
normalization and validation are exactly what the worker sends. Outputs land
where score_text_layer.py and score_v2_method.py read them.

Usage (repo root, search-service venv):
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> \
      [--transport openrouter|anthropic|openrouter-batch] [--limit N] [--concurrency N] \
      [--batch-id ID]

openrouter-batch sends the set as one nightly-style OpenRouter batch with the
worker's own builder (worker/parsing/batch.py), so the parity gate measures
exactly what the nightly batch stores.

--concurrency N (default 4) caps simultaneous real-time requests; use 1 when
concurrent in-flight credit reservations 402.

--batch-id ID collects this batch instead of submitting a new one (openrouter-batch).

Keys, never printed or written to output:
  openrouter  OPENROUTER_API_KEY if set, else the login-Keychain item
              run_openrouter.py stores (account askwri-parser-eval,
              service openrouter-api-key)
  anthropic   the SDK's own resolution: ANTHROPIC_API_KEY or an
              `ant auth login` profile. Same params as scripts/batch_parse.py,
              sent synchronously, so the gate measures what the batch produces.
Prints the page count and an estimate before calling anything; --limit caps
the pages sent.
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "search-service"))
from pydantic import SecretStr  # noqa: E402

from app.config import get_settings  # noqa: E402
from worker.parsing import ladder, policy  # noqa: E402
from worker.parsing.pages import split_pages  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("set_dir", type=pathlib.Path)
ap.add_argument("--transport", choices=["openrouter", "anthropic", "openrouter-batch"], default="openrouter")
ap.add_argument("--limit", type=int)
ap.add_argument("--concurrency", type=int, default=4)
ap.add_argument("--batch-id", dest="batch_id")
a = ap.parse_args()
SET = a.set_dir
manifest = json.loads((SET / "manifest.json").read_text())
out = SET / "adapter" / f"sonnet-{policy.POLICY_VERSION}-{a.transport}"
out.mkdir(parents=True, exist_ok=True)
settings = get_settings()

if a.transport in ("openrouter", "openrouter-batch"):
    key = os.environ.get("OPENROUTER_API_KEY") or subprocess.run(
        ["security", "find-generic-password", "-a", "askwri-parser-eval", "-s", "openrouter-api-key", "-w"],
        capture_output=True, text=True).stdout.strip()
    if not key:
        sys.exit("No OpenRouter key (OPENROUTER_API_KEY or the Keychain item); nothing sent.")
    settings = settings.model_copy(update={"openrouter_api_key": SecretStr(key)})
else:
    import anthropic
    client = anthropic.Anthropic()


def parse_anthropic(page) -> tuple[str, dict]:
    # Streaming only because the SDK rejects a non-streaming request that may run
    # past 10 minutes at max_tokens=24000. Same params; the Batch API is async
    # and non-streaming, so this changes nothing the batch sends.
    with client.messages.stream(**policy.anthropic_params(settings.parse_model, page.pdf)) as s:
        msg = s.get_final_message()
    finish = {"end_turn": "stop", "max_tokens": "length"}.get(msg.stop_reason, msg.stop_reason)
    text = policy.normalize("".join(c.text for c in msg.content if c.type == "text"))
    problem = policy.page_problem(text, finish, page.layer_chars)
    if problem:
        raise RuntimeError(f"page {page.number}: {problem}")
    return text, {"input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens}


def one(ident: str) -> dict:
    row = {"id": ident, "transport": a.transport, "policy": policy.POLICY_VERSION,
           "fingerprint": policy.fingerprint()}
    t = time.monotonic()
    # A .md from an earlier successful run must not outlive this attempt — before the
    # try, so an unreadable source page cannot leave the stale file behind.
    (out / f"{ident}.md").unlink(missing_ok=True)
    try:
        # Inside the try: one unreadable page file is an errored row, not a dead run.
        page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
        if a.transport == "openrouter":
            outcome = ladder.resolve(settings, page)
            row.update(cost=outcome.cost, method=outcome.method, input_tokens=outcome.input_tokens,
                       output_tokens=outcome.output_tokens, reasoning_tokens=outcome.reasoning_tokens)
            if outcome.status != "done":
                raise RuntimeError(f"page {page.number}: {outcome.error}")
            text = outcome.text
        else:
            text, usage = parse_anthropic(page)
            row.update(usage)
        (out / f"{ident}.md").write_text(text)
        row.update(status="ok", chars=len(text), html_table=policy.has_html_table(text))
    except Exception as e:  # noqa: BLE001: record and continue; scoring shows the gap
        row.update(status="error", error=type(e).__name__, detail=str(e)[:300])
        if a.transport == "openrouter":
            row["cost"] = getattr(e, "cost", 0)   # a page can fail after a paid attempt
    row["seconds"] = round(time.monotonic() - t, 2)
    print(ident, row["status"], row.get("chars"), flush=True)
    return row


idents = [f"{d['id']}--p{p}" for d in manifest["documents"] for p in d["selected_pdf_pages"]]
idents = idents[:a.limit] if a.limit else idents


def run_batch(idents: list) -> list:
    """All pages as one OpenRouter batch with the worker's own item builder;
    waits for it, then writes each page's text where the scorers read it."""
    import base64

    # Scorers read the .md files directly. A rejected/interrupted run or a
    # smaller --limit must not leave successful output from a previous batch.
    for previous in out.glob("*.md"):
        previous.unlink()
    (out / "results.json").unlink(missing_ok=True)

    from worker.parsing import batch as nightly, batch_client, pagefiles
    from worker.parsing.openrouter import FINISH
    from app import config
    config.get_settings.cache_clear()
    # batch_client reads the key through get_settings(): give it this run's key.
    batch_client.get_settings = lambda: settings
    pages, items = {}, []
    for k, ident in enumerate(idents):
        page = split_pages((SET / "source-pages" / f"{ident}.pdf").read_bytes())[0]
        pages[f"p{k}"] = (ident, page)
        if settings.parse_batch_file_transport == "inline":
            src = {"type": "base64", "media_type": "application/pdf",
                   "data": base64.b64encode(page.pdf).decode()}
        else:
            key = f"{settings.parse_pages_s3_prefix}parity/{k}.pdf"
            pagefiles.put(key, page.pdf)
            src = {"type": "url", "url": pagefiles.url(key)}
        items.append({"custom_id": f"p{k}", "body": policy.batch_message_params(src)})
    if a.batch_id:
        batch_id = a.batch_id
        print("batch", batch_id, "adopted; polling every 60s", flush=True)
    else:
        batch_id = batch_client.create(settings.parse_batch_route, items)["id"]
        print("batch", batch_id, "submitted; polling every 60s", flush=True)
    # OpenRouter 503s a status GET for the first seconds after a submit; the worker's
    # own collector just waits out the next poll, so a paid batch must not be lost here.
    failures = 0
    while True:
        try:
            b = batch_client.get(batch_id)
            failures = 0
        except batch_client.BatchAPIError as e:
            failures += 1
            if failures >= 30:
                raise
            print("batch", batch_id, "poll failed:", e, "- retry", failures, "of 30", flush=True)
            time.sleep(60)
            continue
        if b.get("status") in batch_client.TERMINAL:
            break
        time.sleep(60)
    for attempt in range(1, 11):
        try:
            got = list(batch_client.results(batch_id))  # a generator: read it whole
            break
        except batch_client.BatchAPIError as e:
            if attempt == 10:
                raise
            print("results read failed:", e, "- retry", attempt, "of 10", flush=True)
            time.sleep(60)
    results = {str(it.get("custom_id")): it for it in got}
    rows = []
    for cid, (ident, page) in pages.items():
        row = {"id": ident, "transport": a.transport, "policy": policy.POLICY_VERSION,
               "fingerprint": policy.fingerprint()}
        (out / f"{ident}.md").unlink(missing_ok=True)
        message, problem = nightly._body(results.get(cid))
        if message is not None and not nightly._served_ok(message.get("model"), settings):
            message, problem = None, f"served {message.get('model')!r}"
        if message is not None:
            text = policy.normalize(nightly._text(message))
            stop = message.get("stop_reason")
            problem = policy.page_problem(text, FINISH.get(stop, stop), page.layer_chars)
        if problem:
            row.update(status="error", detail=problem)
        else:
            usage = message.get("usage") or {}
            (out / f"{ident}.md").write_text(text)
            row.update(status="ok", chars=len(text), html_table=policy.has_html_table(text),
                       input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
        print(ident, row["status"], row.get("chars"), flush=True)
        rows.append(row)
    print("billed $%.4f" % float((b.get("usage") or {}).get("cost") or 0.0), flush=True)
    return rows


print(f"{len(idents)} pages, about ${len(idents) * 0.023:.2f} at the dense-page rate", flush=True)
if a.transport == "openrouter-batch":
    rows = run_batch(idents)
else:
    with ThreadPoolExecutor(a.concurrency) as pool:
        rows = list(pool.map(one, idents))
(out / "results.json").write_text(json.dumps(rows, indent=2))
if a.transport == "anthropic":
    print("DONE", out, "cost n/a (anthropic tokens recorded)")
elif a.transport == "openrouter":
    print("DONE", out, "cost $%.2f" % sum(r.get("cost", 0) for r in rows))
else:
    # Per-item cost is null in a batch reply; the batch object billed total is printed above.
    print("DONE", out, "cost billed above")
