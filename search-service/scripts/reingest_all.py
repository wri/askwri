"""Bulk re-ingest: enqueue every non-withdrawn document at the parse stage.

The Python-native equivalent of the admin reenqueueIngestion (bake-off plan
§6.1 #3): inserts an ingestion_jobs row at stage=NULL per doc, so the worker
re-runs parse → language → summarize → classify → embed → publish. enqueue()
is idempotent — docs with an open (queued/running) job are counted, not
duplicated. This is the re-parse trigger; POST /reindex does NOT re-parse.

Run: cd search-service && ./venv/bin/python -m scripts.reingest_all
     cd search-service && ./venv/bin/python -m scripts.reingest_all --ids <uuid>,<uuid>
     cd search-service && ./venv/bin/python -m scripts.reingest_all --ids <uuid>,<uuid> --reparse
     cd search-service && ./venv/bin/python -m scripts.reingest_all --ids <uuid>,<uuid> --immediate

--ids narrows the run to specific documents (repairing a handful of docs
without paying for a full-corpus re-parse). The filter is applied in SQL, so
an unknown id enqueues nothing rather than falling back to the whole corpus.
"""
import argparse
import logging

from app.db import get_pool
from worker.queue import enqueue

logger = logging.getLogger(__name__)


def reingest_all(ids: list[str] | None = None, reparse: bool = False, immediate: bool = False) -> int:
    """Enqueue non-withdrawn documents at the parse stage.

    ids=None re-ingests the whole corpus; an explicit list narrows it, and an
    explicit EMPTY list is a no-op (never a full run).
    """
    if ids is not None and not ids:
        return 0
    sql = "SELECT id FROM documents WHERE status <> 'withdrawn'"
    params = None
    if ids is not None:
        sql += " AND id = ANY(%s)"
        params = (ids,)
    sql += " ORDER BY created_at, external_id"
    with get_pool().connection() as conn:
        doc_ids = [r[0] for r in conn.execute(sql, params).fetchall()]
        if reparse:
            # Clear the cache stamp so the parse stage misses and re-parses with
            # the current backend. The old text keeps serving until the new
            # parse is written. Only the named documents; never the corpus.
            conn.execute("UPDATE document_texts SET parsed_content_hash = NULL "
                         "WHERE document_id = ANY(%s)", (doc_ids,))
            # The finished pages of the current content are what the parse stage
            # reuses; a deliberate re-parse must start from nothing.
            conn.execute("DELETE FROM parse_pages WHERE document_id = ANY(%s)", (doc_ids,))
            # The pages an open job was parked for no longer exist: left
            # awaiting_batch it is never claimed and nothing collects it.
            conn.execute("UPDATE ingestion_jobs SET awaiting_batch = false, updated_at = now() "
                         "WHERE document_id = ANY(%s) AND status = 'queued'", (doc_ids,))
        for doc_id in doc_ids:
            enqueue(conn, doc_id, parse_mode="immediate" if immediate else "nightly")
    return len(doc_ids)


def _build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ids",
        type=lambda v: [s.strip() for s in v.split(",") if s.strip()],
        default=None,
        help="comma-separated document ids; omit to re-ingest every document",
    )
    parser.add_argument(
        "--immediate",
        action="store_true",
        help="parse now at full price instead of in the nightly batch; requires --ids",
    )
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="re-parse the named documents with the current parser (costs money); requires --ids",
    )
    return parser


def _parse_args(argv=None):
    return _build_parser().parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.reparse and args.ids is None:
        parser.error("--reparse requires --ids")
    if args.immediate and args.ids is None:
        parser.error("--immediate requires --ids")
    try:
        n = reingest_all(args.ids, reparse=args.reparse, immediate=args.immediate)
    finally:
        get_pool().close()
    scope = "full re-ingest" if args.ids is None else f"{len(args.ids)} requested id(s)"
    logger.info(f"enqueued {n} documents ({scope})")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
