"""One-time Sonnet re-parse of an environment's existing documents through the
Anthropic Message Batches API (half the per-token price of the worker's
OpenRouter path), written as document_texts rows the worker then re-uses.

Same parse policy as the worker (worker/parsing/policy.py, pages.py): same
model, prompt, budget, effort, page split, blank rule and validation. Rows are
stamped as the worker stamps (parse_backend='sonnet',
parse_model='<model>+<POLICY_VERSION>'), and the parse stage re-uses any
sonnet row whose bytes match, so a re-ingest makes no parser call. Every step
re-checks the policy fingerprint and refuses to mix two policies in one run.

Steps (resumable; state lives in WORK, a durable directory outside the repo):
  plan WORK --bucket B [--ids-file F]   select, download, split, estimate (read-only DB)
  submit WORK --budget-usd N            send every pending page (spends money)
  fetch WORK                            wait for batches; store raw results
  retry WORK --budget-usd N             resubmit errored/expired/failed pages
  assemble WORK                         per-document text; list incomplete docs
  load WORK [--apply] [--batch-size N]  write texts + enqueue re-ingest, N docs
                                        at a time, waiting for each group

Key: the Anthropic SDK reads ANTHROPIC_API_KEY or an `ant auth login` profile.
Never put the key in a file, a command line, or this repository.

DB-touching steps (plan, load) go through the environment helper, which cds to
the repo root, hence the inner cd:
  ./scripts/with-remote-env.sh production bash -c \
    'cd search-service && ./venv/bin/python -m scripts.batch_parse plan ~/WORK --bucket askwri-data'
"""
import argparse
import json
import math
import sys
import time
from pathlib import Path

from app.env import load_env

load_env()  # same bootstrap as worker/main.py (boto3 reads os.environ)

from app.config import get_settings  # noqa: E402
from worker.parsing import pages as pg, policy  # noqa: E402

# Estimate for the budget gate only: half the dense-page OpenRouter rate
# ($23 per 1,000 pages), so on the high side. `fetch` reports real spend.
EST_USD_PER_PAGE = 0.0115
BATCH_MAX_BYTES = 200 * 1024 * 1024   # API limit 256 MB; headroom for framing
BATCH_MAX_COUNT = 90_000              # API limit 100,000
USD_PER_MTOK_IN, USD_PER_MTOK_OUT = 1.0, 5.0   # Sonnet 5.5 batch rates


def stamp_model() -> str:
    return f"{get_settings().parse_model}+{policy.POLICY_VERSION}"


def custom_id(content_hash: str, page: int) -> str:
    return f"h{content_hash[:40]}-p{page}"


def parse_custom_id(cid: str) -> tuple[str, int]:
    h, p = cid[1:].rsplit("-p", 1)
    return h, int(p)


def page_request(content_hash: str, page: pg.SourcePage, model: str) -> dict:
    return {"custom_id": custom_id(content_hash, page.number),
            "params": policy.anthropic_params(model, page.pdf)}


def chunk_requests(reqs: list, max_bytes: int = BATCH_MAX_BYTES,
                   max_count: int = BATCH_MAX_COUNT) -> list[list]:
    chunks, cur, size = [], [], 2
    for r in reqs:
        n = len(json.dumps(r)) + 2
        if cur and (size + n > max_bytes or len(cur) >= max_count):
            chunks.append(cur)
            cur, size = [], 2
        cur.append(r)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def check_budget(pages_to_send: int, budget_usd: float) -> float:
    if not (math.isfinite(budget_usd) and budget_usd > 0):
        raise SystemExit(f"budget must be a positive finite dollar amount, got {budget_usd!r}; "
                         "nothing submitted")
    est = pages_to_send * EST_USD_PER_PAGE
    if est > budget_usd:
        raise SystemExit(f"estimated ${est:,.0f} for {pages_to_send} pages exceeds the "
                         f"budget ${budget_usd:,.0f}; nothing submitted")
    return est


def load_manifest(work: Path) -> dict:
    m = json.loads((work / "manifest.json").read_text())
    if m["fingerprint"] != policy.fingerprint():
        raise SystemExit("the parse policy changed since `plan` ran; start a new WORK dir")
    if m["stamp"] != stamp_model():
        raise SystemExit(f"the parse model changed since `plan` ran "
                         f"(plan used {m['stamp']}, now {stamp_model()}); start a new WORK dir")
    return m


def _save(directory: Path, name: str, obj) -> None:
    tmp = directory / f".{name}.tmp"
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    tmp.replace(directory / name)


def cmd_plan(work: Path, bucket: str, ids_file: str | None) -> None:
    from app.db import get_pool
    (work / "pdfs").mkdir(parents=True, exist_ok=True)
    ids = [l.strip() for l in Path(ids_file).read_text().splitlines() if l.strip()] if ids_file else None
    sql = """SELECT DISTINCT ON (content_hash) id::text, external_id, content_hash, s3_key
             FROM documents
             WHERE status <> 'withdrawn' AND content_hash IS NOT NULL AND s3_key IS NOT NULL"""
    params: tuple = ()
    if ids is not None:
        sql += " AND id = ANY(%s::uuid[])"
        params = (ids,)
    sql += " ORDER BY content_hash, updated_at DESC"
    with get_pool().connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    from app.s3_client import s3_client

    s3 = s3_client()
    docs, skipped = {}, []
    for doc_id, ext, h, key in rows:
        path = work / "pdfs" / f"{h}.pdf"
        if not path.exists():
            try:
                path.write_bytes(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            except s3.exceptions.NoSuchKey:
                skipped.append((ext, "PDF missing in S3"))
                continue
        split = pg.split_pages(path.read_bytes())
        too_big = [p.number for p in split if len(p.pdf) > policy.MAX_PAGE_PDF_BYTES]
        if too_big:
            skipped.append((ext, f"pages over the request limit: {too_big}"))
            continue
        docs[h] = {"document_id": doc_id, "external_id": ext, "pages": len(split),
                   "blank": [p.number for p in split if p.blank],
                   "layer_chars": {str(p.number): p.layer_chars for p in split}}
    send = sum(d["pages"] - len(d["blank"]) for d in docs.values())
    _save(work, "manifest.json", {"fingerprint": policy.fingerprint(), "stamp": stamp_model(),
                                  "docs": docs, "skipped": skipped})
    print(f"{len(docs)} documents, {send} pages to send, "
          f"{sum(len(d['blank']) for d in docs.values())} blank pages skipped, "
          f"{len(skipped)} documents skipped; estimate ${send * EST_USD_PER_PAGE:,.0f}")


def _pending(work: Path, m: dict, only: set[str] | None) -> list:
    model = get_settings().parse_model
    reqs = []
    for h in m["docs"]:
        for p in pg.split_pages((work / "pdfs" / f"{h}.pdf").read_bytes()):
            if p.blank:
                continue
            if only is None or custom_id(h, p.number) in only:
                reqs.append(page_request(h, p, model))
    return reqs


def _submit(work: Path, reqs: list, budget_usd: float) -> None:
    import anthropic
    check_budget(len(reqs), budget_usd)
    client = anthropic.Anthropic()
    state_path = work / "batches.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else []
    for chunk in chunk_requests(reqs):
        b = client.messages.batches.create(requests=chunk)
        state.append({"id": b.id, "count": len(chunk), "fetched": False})
        _save(work, "batches.json", state)
        print(f"submitted {b.id}: {len(chunk)} pages")


def cmd_submit(work: Path, budget_usd: float) -> None:
    m = load_manifest(work)
    if (work / "batches.json").exists():
        raise SystemExit("already submitted; use `fetch` / `retry`")
    _submit(work, _pending(work, m, None), budget_usd)


def _results(work: Path) -> dict[str, dict]:
    """Latest result per custom_id across every fetched batch, in fetch order."""
    out = {}
    for f in sorted((work / "results").glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        for line in f.read_text().splitlines():
            r = json.loads(line)
            out[r["custom_id"]] = r
    return out


def cmd_retry(work: Path, budget_usd: float) -> None:
    state_path = work / "batches.json"
    if state_path.exists() and any(not b.get("fetched")
                                   for b in json.loads(state_path.read_text())):
        raise SystemExit("a submitted batch has not been fetched; run `fetch` before `retry` "
                         "(resubmitting now would double-spend)")
    m = load_manifest(work)
    res = _results(work)
    bad = set()
    for h, d in m["docs"].items():
        for n in range(1, d["pages"] + 1):
            if n in d["blank"]:
                continue
            cid = custom_id(h, n)
            r = res.get(cid)
            if r is None or r["type"] != "succeeded" or policy.page_problem(
                    policy.normalize(r["text"]), r["finish"], d["layer_chars"][str(n)]):
                bad.add(cid)
    print(f"{len(bad)} pages to resubmit")
    if bad:
        _submit(work, _pending(work, m, bad), budget_usd)


def cmd_fetch(work: Path) -> None:
    import anthropic
    client = anthropic.Anthropic()
    (work / "results").mkdir(exist_ok=True)
    state = json.loads((work / "batches.json").read_text())
    tokens_in = tokens_out = 0
    for b in state:
        if b["fetched"]:
            continue
        while client.messages.batches.retrieve(b["id"]).processing_status != "ended":
            print(f"{b['id']}: processing; waiting 60s", flush=True)
            time.sleep(60)
        lines = []
        for r in client.messages.batches.results(b["id"]):
            row = {"custom_id": r.custom_id, "type": r.result.type, "finish": None, "text": ""}
            if r.result.type == "succeeded":
                msg = r.result.message
                row["finish"] = {"end_turn": "stop", "max_tokens": "length"}.get(
                    msg.stop_reason, msg.stop_reason)
                row["text"] = "".join(c.text for c in msg.content if c.type == "text")
                tokens_in += msg.usage.input_tokens
                tokens_out += msg.usage.output_tokens
            lines.append(json.dumps(row, ensure_ascii=False))
        (work / "results" / f"{b['id']}.jsonl").write_text("\n".join(lines))
        b["fetched"] = True
        _save(work, "batches.json", state)
    usd = tokens_in / 1e6 * USD_PER_MTOK_IN + tokens_out / 1e6 * USD_PER_MTOK_OUT
    print(f"fetched; this run billed about ${usd:,.2f} ({tokens_in:,} in / {tokens_out:,} out)")


def assemble_doc(d: dict, results: dict[int, tuple[str, str]]) -> tuple[str, list, list]:
    """results: {page: (finish, raw text)} -> (full_text, boundaries, problems)."""
    texts, problems = {}, []
    for n in range(1, d["pages"] + 1):
        if n in d["blank"]:
            continue
        if n not in results:
            problems.append(f"page {n}: no result")
            continue
        finish, raw = results[n]
        text = policy.normalize(raw)
        problem = policy.page_problem(text, finish, d["layer_chars"][str(n)])
        if problem:
            problems.append(f"page {n}: {problem}")
        texts[n] = text
    full, bounds = pg.stitch(texts)
    return full, bounds, problems


def cmd_assemble(work: Path) -> None:
    m = load_manifest(work)
    res = _results(work)
    (work / "texts").mkdir(exist_ok=True)
    done, incomplete, html = 0, [], 0
    for h, d in m["docs"].items():
        per_page = {}
        for n in range(1, d["pages"] + 1):
            r = res.get(custom_id(h, n))
            if r and r["type"] == "succeeded":
                per_page[n] = (r["finish"], r["text"])
        full, bounds, problems = assemble_doc(d, per_page)
        if problems:
            incomplete.append({"content_hash": h, "external_id": d["external_id"],
                               "problems": problems[:5]})
            # A text file from a previous run must not survive a re-assemble.
            (work / "texts" / f"{h}.json").unlink(missing_ok=True)
            continue
        html += policy.has_html_table(full)
        _save(work / "texts", f"{h}.json", {"full_text": full, "page_boundaries": bounds})
        done += 1
    _save(work, "incomplete.json", incomplete)
    print(f"{done} documents assembled, {len(incomplete)} incomplete (incomplete.json), "
          f"{html} with an HTML table")


def _wait_for_open_jobs(ids: list, label: str) -> None:
    """Block until no document in the group has a queued/running ingestion job.

    Jobs parked for the nightly batch are not waited on: `load` writes text the
    parse stage re-uses, so its own jobs never park, and an unrelated parked job
    would otherwise block the load until morning.
    """
    from app.db import get_pool
    while True:
        with get_pool().connection() as conn:
            still_open = conn.execute(
                """SELECT count(*) FROM ingestion_jobs
                   WHERE document_id = ANY(%s) AND status IN ('queued','running')
                     AND NOT awaiting_batch""",
                (ids,)).fetchone()[0]
        if not still_open:
            return
        print(f"{label}: {still_open} jobs open; waiting 30s", flush=True)
        time.sleep(30)


def _stop_on_failed_jobs(ids: list, label: str) -> None:
    """Stop the load if any document's latest job in the group ended in 'error'.

    An errored job is no longer open, so _wait_for_open_jobs clears on it; the
    document is left in 'processing', out of search (#563). Advancing would
    strand it silently, so name it and stop instead.
    """
    from app.db import get_pool
    with get_pool().connection() as conn:
        failed = conn.execute(
            """SELECT d.external_id, left(coalesce(last.error, ''), 200)
               FROM (SELECT DISTINCT ON (j.document_id) j.document_id, j.status, j.error
                       FROM ingestion_jobs j WHERE j.document_id = ANY(%s)
                      ORDER BY j.document_id, j.created_at DESC) last
               JOIN documents d ON d.id = last.document_id
               WHERE last.status = 'error'""",
            (ids,)).fetchall()
    if failed:
        lines = "\n".join(f"  {ext}: {err}" for ext, err in failed)
        sys.exit(f"{label}: {len(failed)} job(s) failed; load stopped.\n{lines}\n"
                 "Their text is loaded but they are out of search. Re-ingest them with "
                 "`reingest_all --ids …` (no --reparse: the loaded text is re-used), "
                 "then re-run load; loaded documents are skipped.")


def cmd_load(work: Path, apply: bool, batch_size: int) -> None:
    from psycopg.types.json import Jsonb

    from app.db import get_pool
    from worker.queue import enqueue
    m = load_manifest(work)
    stamp = m["stamp"]
    inc_path = work / "incomplete.json"
    incomplete = ({e["content_hash"] for e in json.loads(inc_path.read_text())
                   if "content_hash" in e} if inc_path.exists() else set())
    # Only what the manifest declares and assembled cleanly; a text file on
    # disk for anything else is stale and must never be loaded.
    hashes = [h for h in m["docs"]
              if (work / "texts" / f"{h}.json").exists() and h not in incomplete]
    with get_pool().connection() as conn:
        rows = conn.execute(
            """SELECT d.id, d.content_hash, t.parse_backend, t.parse_model, t.parsed_content_hash
               FROM documents d LEFT JOIN document_texts t ON t.document_id = d.id
               WHERE d.status <> 'withdrawn' AND d.content_hash = ANY(%s)""",
            (hashes,)).fetchall()
    todo = [(doc_id, h) for doc_id, h, b, mod, pch in rows
            if (b, mod, pch) != ("sonnet", stamp, h)]
    print(f"{len(rows)} target documents match by content_hash; {len(todo)} to load "
          f"({len(rows) - len(todo)} already carry {stamp})")
    if not apply:
        print("dry run: nothing written. Re-run with --apply.")
        return
    for i in range(0, len(todo), batch_size):
        group = todo[i:i + batch_size]
        ids = [g[0] for g in group]
        # Wait BEFORE writing too: enqueue() returns an existing queued/running
        # job, so a job that read the OLD text could finish with no new job
        # enqueued, leaving stale chunks and no error.
        _wait_for_open_jobs(ids, f"group {i // batch_size + 1} before load")
        loaded = []
        with get_pool().connection() as conn:
            with conn.transaction():
                for doc_id, h in group:
                    # Re-check the row inside the transaction: it may have
                    # changed (or been withdrawn) since the outer SELECT.
                    row = conn.execute(
                        "SELECT content_hash, status FROM documents WHERE id = %s",
                        (doc_id,)).fetchone()
                    if row is None or row[0] != h or row[1] == "withdrawn":
                        print(f"skipped {doc_id}: the row changed since planning; not loaded",
                              flush=True)
                        continue
                    t = json.loads((work / "texts" / f"{h}.json").read_text())
                    conn.execute(
                        """INSERT INTO document_texts
                               (document_id, full_text, page_boundaries, char_count,
                                parsed_content_hash, parse_backend, parse_model)
                           VALUES (%s, %s, %s, %s, %s, 'sonnet', %s)
                           ON CONFLICT (document_id) DO UPDATE
                           SET full_text = EXCLUDED.full_text,
                               page_boundaries = EXCLUDED.page_boundaries,
                               char_count = EXCLUDED.char_count,
                               parsed_content_hash = EXCLUDED.parsed_content_hash,
                               parse_backend = EXCLUDED.parse_backend,
                               parse_model = EXCLUDED.parse_model""",
                        (doc_id, t["full_text"], Jsonb(t["page_boundaries"]),
                         len(t["full_text"]), h, stamp))
                    enqueue(conn, doc_id)
                    loaded.append(doc_id)
        # Wait for the group before loading the next. Between this write and the
        # document's embed stage, its chunks still come from the old text, so
        # keep that window to one group's worth of documents.
        _wait_for_open_jobs(ids, f"group {i // batch_size + 1}")
        # Only documents this group enqueued: a skipped one's latest job may be
        # an old failure this run did not cause.
        if loaded:
            _stop_on_failed_jobs(loaded, f"group {i // batch_size + 1}")
        print(f"loaded {min(i + batch_size, len(todo))}/{len(todo)}", flush=True)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("work")
    p.add_argument("--bucket", required=True)
    p.add_argument("--ids-file")
    for name in ("submit", "retry"):
        p = sub.add_parser(name)
        p.add_argument("work")
        p.add_argument("--budget-usd", type=float, required=True)
    for name in ("fetch", "assemble"):
        sub.add_parser(name).add_argument("work")
    p = sub.add_parser("load")
    p.add_argument("work")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--batch-size", type=int, default=20)
    a = ap.parse_args(argv)
    work = Path(a.work).expanduser()
    {"plan": lambda: cmd_plan(work, a.bucket, a.ids_file),
     "submit": lambda: cmd_submit(work, a.budget_usd),
     "retry": lambda: cmd_retry(work, a.budget_usd),
     "fetch": lambda: cmd_fetch(work),
     "assemble": lambda: cmd_assemble(work),
     "load": lambda: cmd_load(work, a.apply, a.batch_size)}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
