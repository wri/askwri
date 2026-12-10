"""Run the PRODUCTION parse policy over a parser-eval page set.

Unlike run_openrouter.py (which reproduces the evaluation), this imports
search-service/worker/parsing, so prompt, budget, effort, routing pin,
normalization and validation are exactly what the worker sends. Outputs land
where score_text_layer.py and score_v2_method.py read them.

Usage (repo root, search-service venv):
  search-service/venv/bin/python evaluation/parser-eval/run_adapter.py <set_dir> \
      [--transport openrouter|anthropic] [--limit N]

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
ap.add_argument("--transport", choices=["openrouter", "anthropic"], default="openrouter")
ap.add_argument("--limit", type=int)
a = ap.parse_args()
SET = a.set_dir
manifest = json.loads((SET / "manifest.json").read_text())
out = SET / "adapter" / f"sonnet-{policy.POLICY_VERSION}-{a.transport}"
out.mkdir(parents=True, exist_ok=True)
settings = get_settings()

if a.transport == "openrouter":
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
print(f"{len(idents)} pages, about ${len(idents) * 0.023:.2f} at the dense-page rate", flush=True)
with ThreadPoolExecutor(4) as pool:
    rows = list(pool.map(one, idents))
(out / "results.json").write_text(json.dumps(rows, indent=2))
if a.transport == "anthropic":
    print("DONE", out, "cost n/a (anthropic tokens recorded)")
else:
    print("DONE", out, "cost $%.2f" % sum(r.get("cost", 0) for r in rows))
