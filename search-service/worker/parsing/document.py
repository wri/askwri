"""A whole document under the parse policy: pages in parallel, all or nothing."""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.config import get_settings
from worker.parsing import policy
from worker.parsing.openrouter import parse_page
from worker.parsing.pages import split_pages, stitch

logger = logging.getLogger(__name__)


def check_parse_config(settings) -> None:
    """At worker start: a misconfigured parser stops the worker rather than
    failing every job it claims."""
    if settings.parse_backend == "sonnet" and not settings.openrouter_api_key.get_secret_value():
        raise SystemExit("PARSE_BACKEND=sonnet requires OPENROUTER_API_KEY; refusing to start")


def parse_document(content: bytes) -> tuple[str, list]:
    settings = get_settings()
    pages = split_pages(content)
    for p in pages:
        if len(p.pdf) > policy.MAX_PAGE_PDF_BYTES:
            raise RuntimeError(
                f"page {p.number} is {len(p.pdf) / 1048576:.1f} MB as a single-page PDF, "
                f"over the {policy.MAX_PAGE_PDF_BYTES / 1048576:.0f} MB request limit")
    todo = [p for p in pages if not p.blank]
    stop = threading.Event()
    texts: dict[int, str] = {}
    cost = 0.0

    def run(page):
        if stop.is_set():
            return page.number, None, 0.0
        text, c = parse_page(settings, page)
        return page.number, text, c

    with ThreadPoolExecutor(max_workers=settings.parse_concurrency) as pool:
        futures = [pool.submit(run, p) for p in todo]
        try:
            for f in as_completed(futures):
                number, text, c = f.result()
                cost += c
                if text is not None:
                    texts[number] = text
        except Exception:
            # Fail the document: nothing partial is stored, and pages not yet
            # started are not paid for.
            stop.set()
            for f in futures:
                f.cancel()
            raise
    logger.info("sonnet parse: %d pages (%d blank, skipped), %d sent, billed $%.4f",
                len(pages), len(pages) - len(todo), len(todo), cost)
    return stitch(texts)
