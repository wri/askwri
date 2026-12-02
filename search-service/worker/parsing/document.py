"""A whole document under the parse policy: pages in parallel, all or nothing."""
import logging
import re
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
        done: set = set()
        try:
            for f in as_completed(futures):
                try:
                    number, text, c = f.result()
                except Exception as exc:
                    # A failed page still billed for its paid attempts; count it
                    # before the document fails so the spend is not invisible.
                    cost += getattr(exc, "cost", 0.0)
                    done.add(f)
                    raise
                done.add(f)
                cost += c
                if text is not None:
                    texts[number] = text
        except Exception:
            # Fail the document: nothing partial is stored, and pages not yet
            # started are not paid for.
            stop.set()
            for f in futures:
                f.cancel()
            # Pages already in flight finish and are billed; collect their cost
            # too, so the failure log does not under-report spend.
            for f in futures:
                if f in done or f.cancelled():
                    continue
                try:
                    _, _, c = f.result()
                except Exception as exc:
                    c = getattr(exc, "cost", 0.0)
                cost += c
            logger.info("sonnet parse failed: %d pages (%d blank, skipped), %d sent, "
                        "billed $%.4f for the pages that returned",
                        len(pages), len(pages) - len(todo), len(todo), cost)
            raise
    logger.info("sonnet parse: %d pages (%d blank, skipped), %d sent, billed $%.4f",
                len(pages), len(pages) - len(todo), len(todo), cost)
    return stitch(texts)
