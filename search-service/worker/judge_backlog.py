"""Run the metadata judge over every needs_review document, without re-ingesting.

Dry run by default: each document's statements execute inside a transaction
that is rolled back, so the output is what --apply would do, and nothing is
written (the same convention as scripts/mirror-qa-to-production.sh). --apply
commits per document and refreshes the search service's passage context once
at the end if anything was promoted.

Promotes regardless of JUDGE_AUTOPROMOTE: running --apply is the decision.
Threshold and model come from settings (judge_threshold, judge_model).

Run inside the worker container, where the WRI key and /reindex are reachable:
  python -m worker.judge_backlog                 # dry run
  python -m worker.judge_backlog --apply
  python -m worker.judge_backlog --apply --ids <uuid>,<uuid>
"""
import argparse
import logging
from collections import Counter

# Reached through the stage module so both the judge call and the /reindex
# refresh resolve at call time (the judge stage's tests patch that seam).
from app.db import get_pool
from worker.stages import judge as judge_stage

logger = logging.getLogger(__name__)


def _verdict(outcome) -> str:
    if outcome.promoted:
        return "promoted"
    if outcome.skipped:
        return "skipped"
    if outcome.error:
        return "error"
    return "held"


def judge_backlog(apply: bool, ids: list[str] | None = None) -> Counter:
    if ids is not None and not ids:
        return Counter()
    sql = "SELECT id FROM documents WHERE status = 'needs_review'"
    params = None
    if ids is not None:
        sql += " AND id = ANY(%s::uuid[])"
        params = (ids,)
    sql += " ORDER BY created_at, external_id"
    with get_pool().connection() as conn:
        doc_ids = [r[0] for r in conn.execute(sql, params).fetchall()]

    counts: Counter = Counter()
    for doc_id in doc_ids:
        # The judge only promotes from a passing verdict, so a dry run's
        # "promoted" is exactly what --apply would promote.
        with get_pool().connection() as conn:
            with conn.transaction(force_rollback=not apply):
                outcome = judge_stage.judge_document(conn, doc_id, autopromote=True)
        verdict = _verdict(outcome)
        counts[verdict] += 1
        detail = outcome.skipped or outcome.error or f"score {outcome.score} weakest {outcome.weakest}"
        print(f"{'APPLY' if apply else 'DRY'} {verdict:<9} {outcome.external_id} {detail}", flush=True)

    if apply and counts["promoted"]:
        judge_stage._refresh_passage_context("judge_backlog")
    print(f"{'APPLIED' if apply else 'DRY RUN'}: {dict(counts)} of {len(doc_ids)} needs_review documents",
          flush=True)
    return counts


def _build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    parser.add_argument(
        "--ids", type=lambda v: [s.strip() for s in v.split(",") if s.strip()], default=None,
        help="comma-separated document ids; omit for every needs_review document")
    return parser


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    args = _build_parser().parse_args()
    judge_backlog(apply=args.apply, ids=args.ids)
