"""A whole document under the parse policy: page by page, resumable.

parse_with_pages(doc, mode, load_bytes) -> ParsedText | DEFERRED | None
  1. Load this source file's rows from parse_pages. None yet: split the PDF
     (streaming), store each non-blank page's file, insert the rows in one
     transaction. load_bytes() is called only then; None means no file.
  2. Any page 'submitted': DEFERRED. A page a batch may still return is never
     sent again.
     Nightly mode with the batch on and any non-oversized page 'pending':
     DEFERRED; the midnight batch takes it. Oversized pages never go in a batch.
  3. Every 'pending' or 'returned' page through the ladder, page-parallel. Each
     outcome is written as it arrives, so a failure keeps every finished page.
  4. Stitch the done/fallback pages; notes name the pages that took the image,
     or fallback path or were flagged low_quality.
No pooled connection is held while a model call is in flight.
"""
import hashlib
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from app.config import get_settings
from app.db import get_pool
from worker.parsing import ladder, pagefiles, pages, policy, store
from worker.parsing.openrouter import Attempt

logger = logging.getLogger(__name__)

DEFERRED = "deferred"
FINISHED = ("done", "fallback")


@dataclass
class ParsedText:
    full_text: str
    boundaries: list
    notes: dict
    page_keys: list = field(default_factory=list)


def check_parse_config(settings) -> None:
    """At worker start: a misconfigured parser stops the worker rather than
    failing every job it claims."""
    if settings.parse_backend == "sonnet":
        if not settings.openrouter_api_key.get_secret_value():
            raise SystemExit("PARSE_BACKEND=sonnet requires OPENROUTER_API_KEY; refusing to start")
        # Same rule as tests/test_model_pins.py:test_parser_routes_name_the_same_model:
        # the stamp records parse_model, the call goes to parse_openrouter_model.
        expected = "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", settings.parse_model)
        if settings.parse_openrouter_model != expected:
            raise SystemExit(
                f"PARSE_MODEL={settings.parse_model} and "
                f"PARSE_OPENROUTER_MODEL={settings.parse_openrouter_model} name different models "
                f"(expected route {expected}); fix PARSE_MODEL/PARSE_OPENROUTER_MODEL")


def _conn():
    return get_pool().connection()


def _split(document_id, content_hash: str, content: bytes) -> list:
    new = []
    for p in pages.iter_pages(content):
        if p.blank:
            continue
        key = pagefiles.key_for(content_hash, p.number)
        pagefiles.put(key, p.pdf)
        new.append(store.NewPage(p.number, key, p.layer_chars, len(p.pdf) > policy.MAX_PAGE_PDF_BYTES))
    with _conn() as conn:
        store.insert_split(conn, document_id, content_hash, new)
        return store.load(conn, document_id, content_hash)


def _first(row) -> Attempt | None:
    """The batch's reply for a 'returned' row, or None (start fresh)."""
    if row.status != "returned" or not row.finish:
        return None
    return Attempt(text=row.text or "", finish=row.finish, cost=float(row.cost or 0.0),
                   input_tokens=row.input_tokens, output_tokens=row.output_tokens,
                   reasoning_tokens=row.reasoning_tokens)


def _run(settings, rows: list) -> None:
    stop = threading.Event()
    spent, failure = 0.0, None

    def task(row):
        if stop.is_set():
            return row, None
        page = pages.SourcePage(row.page_number, pagefiles.get(row.s3_key), row.layer_chars, False)
        return row, ladder.resolve(settings, page, _first(row))

    with ThreadPoolExecutor(max_workers=settings.parse_concurrency) as pool:
        futures = [pool.submit(task, r) for r in rows]
        for f in as_completed(futures):
            if f.cancelled():
                continue
            try:
                row, outcome = f.result()
            except Exception as exc:  # noqa: BLE001: stop the document; keep what finished
                spent += getattr(exc, "cost", 0.0)
                if failure is None:
                    failure = exc
                    stop.set()
                    for g in futures:
                        g.cancel()
                continue
            if outcome is None:
                continue
            spent += outcome.cost
            with _conn() as conn:
                store.save(conn, row.id, outcome)
    if failure is not None:
        logger.info("sonnet parse failed: %d pages to do, billed $%.4f for the pages that returned",
                    len(rows), spent)
        raise failure
    logger.info("sonnet parse: %d pages sent, billed $%.4f", len(rows), spent)


def assemble(rows: list) -> ParsedText:
    unfinished = [r.page_number for r in rows if r.status not in FINISHED]
    if unfinished:
        raise RuntimeError(f"pages left unfinished: {unfinished[:10]}")
    full, bounds = pages.stitch({r.page_number: r.text or "" for r in rows})
    notes: dict[str, list] = {}
    for r in rows:
        if r.method == "image":
            notes.setdefault(r.method, []).append(r.page_number)
        if "low_quality" in r.flags:
            notes.setdefault("low_quality", []).append(r.page_number)
        if r.status == "fallback":
            notes.setdefault("fallback", []).append(r.page_number)
    return ParsedText(full, bounds, notes, [r.s3_key for r in rows])


def parse_with_pages(doc: dict, mode: str, load_bytes):
    settings = get_settings()
    content, content_hash = None, doc.get("content_hash")
    if not content_hash:
        content = load_bytes()
        if content is None:
            return None
        content_hash = hashlib.sha256(content).hexdigest()
    with _conn() as conn:
        rows = store.load(conn, doc["id"], content_hash)
        # A forced new parse discards completed text, but a deferred/retried
        # parse must resume its pages (especially replies already paid for).
        # The rows go and are split again below: left in place, a mixed document
        # would re-stitch its old-policy pages, and dropping only some rows would
        # lose the deleted pages' text entirely.
        if settings.force_reparse and any(r.status in FINISHED for r in rows):
            store.delete_for_documents(conn, [doc["id"]], FINISHED)
            rows = []
    if not rows:
        if content is None:
            content = load_bytes()
            if content is None:
                return None
        rows = _split(doc["id"], content_hash, content)
        content = None   # the whole file is not needed past the split
    if any(r.status == "submitted" for r in rows):
        return DEFERRED
    nightly = mode == "nightly" and settings.parse_batch_enabled
    if nightly and any(r.status == "pending" and not r.oversized for r in rows):
        return DEFERRED
    todo = [r for r in rows if r.status in ("pending", "returned")]
    if todo:
        _run(settings, todo)
        with _conn() as conn:
            rows = store.load(conn, doc["id"], content_hash)
    return assemble(rows)
