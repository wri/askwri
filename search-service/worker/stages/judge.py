"""Stage: metadata judge — verify the extracted metadata; promote if it holds.

Runs after publish, for documents publish left at needs_review with a clean
parse (extraction_confidence >= 0.7: a poor parse is always left for a person;
publish already ends the pipeline for those). One OpenRouter Decisions call
asks a System One model one Noul per judged field (worker/judge.py);
score = the weakest field's probability. At or above settings.judge_threshold
(and with judge_autopromote on) the document goes searchable with
verified_by='judge', audited as source='judge', and the search service's
passage context is refreshed exactly as a human promote does.

Every run appends a metadata_judgments row, including runs with no verdict
(error set). A missing key (JudgeUnavailable) records nothing. The judge only
ever promotes: it never fails the job, and a document it does not promote stays
at needs_review exactly as before.

Design: docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md
"""
import logging
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import get_pool
from worker import judge_client
from worker.judge import (
    FIELDS, JudgeError, JudgeUnavailable, build_questions, doc_score,
    parse_answers, redact_pii, weakest_field,
)
from worker.stages import stage
from worker.stages.parse import _office_vocabulary
from worker.stages.publish import _refresh_passage_context

logger = logging.getLogger(__name__)

MIN_EXTRACTION_CONFIDENCE = 0.7   # publish's gate; below it a person reviews

_DOC_SQL = """SELECT external_id, status, extraction_confidence, title, title_en,
                     authors, doi, year_published, article_type,
                     wri_primary_office, metadata_source
              FROM documents WHERE id = %s"""


@dataclass
class JudgeOutcome:
    external_id: str | None = None
    skipped: str | None = None     # why nothing was judged
    score: float | None = None
    weakest: str | None = None
    promoted: bool = False
    error: str | None = None
    fields: dict = field(default_factory=dict)


def judge_document(conn, document_id, *, autopromote: bool) -> JudgeOutcome:
    """Judge one document on `conn`; the caller owns commit/rollback."""
    settings = get_settings()
    row = conn.execute(_DOC_SQL, (document_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"document {document_id} not found")
    external_id, status, confidence = row[0], row[1], row[2]
    values = dict(zip(FIELDS, row[3:10]))
    provenance = row[10] or {}
    if status != "needs_review":
        return JudgeOutcome(external_id=external_id, skipped=f"status {status}")
    if confidence is None or float(confidence) < MIN_EXTRACTION_CONFIDENCE:
        return JudgeOutcome(external_id=external_id, skipped="low extraction confidence")
    text_row = conn.execute(
        "SELECT full_text FROM document_texts WHERE document_id = %s", (document_id,),
    ).fetchone()
    if not text_row or not (text_row[0] or "").strip():
        return JudgeOutcome(external_id=external_id, skipped="no text")

    questions, skipped = build_questions(values, provenance, _office_vocabulary(conn))
    fields = {f: {"skipped": source} for f, source in skipped.items()}
    model = settings.judge_model
    ps: dict[str, float] = {}
    if not questions:
        # Every judged field is human/external: there is nothing for the judge to
        # verify, and promoting would stamp verified_by='judge' on a document no
        # judge read. Leave it to a person.
        return JudgeOutcome(external_id=external_id, skipped="nothing to judge")
    if questions:
        try:
            body = judge_client.ask(
                {"document_text": redact_pii(text_row[0][: settings.judge_text_chars])}, questions)
            ps = parse_answers(body, list(questions))
            model = body["model"]
        except JudgeUnavailable as exc:
            return JudgeOutcome(external_id=external_id, skipped=str(exc))
        except JudgeError as exc:
            conn.execute(
                """INSERT INTO metadata_judgments
                       (document_id, model, fields, score, threshold, promoted, error)
                   VALUES (%s, %s, %s, NULL, %s, false, %s)""",
                (document_id, model, Jsonb(fields), settings.judge_threshold, str(exc)[:500]),
            )
            return JudgeOutcome(external_id=external_id, error=str(exc), fields=fields)

    for f, p in ps.items():
        fields[f] = {"value": values[f], "p": round(p, 4)}
    score = round(doc_score(ps), 4)
    promoted = False
    with conn.transaction():
        if autopromote and score >= settings.judge_threshold:
            cur = conn.execute(
                """UPDATE documents SET status = 'searchable', verified_by = 'judge',
                          updated_at = now()
                   WHERE id = %s AND status = 'needs_review'""", (document_id,))
            promoted = cur.rowcount == 1
        judgment_id = conn.execute(
            """INSERT INTO metadata_judgments
                   (document_id, model, fields, score, threshold, promoted)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (document_id, model, Jsonb(fields), score, settings.judge_threshold, promoted),
        ).fetchone()[0]
        if promoted:
            conn.execute(
                """INSERT INTO audit_log (source, action, entity_type, entity_id, before, after)
                   VALUES ('judge', 'lifecycle', 'document', %s, %s, %s)""",
                (document_id, Jsonb({"status": "needs_review"}),
                 Jsonb({"status": "searchable", "score": score, "model": model,
                        "judgment_id": str(judgment_id)})),
            )
    return JudgeOutcome(external_id=external_id, score=score, weakest=weakest_field(ps),
                        promoted=promoted, fields=fields)


@stage("judge")
def run(document_id):
    settings = get_settings()
    with get_pool().connection() as conn:
        outcome = judge_document(conn, document_id, autopromote=settings.judge_autopromote)
    if outcome.skipped:
        logger.info(f"{outcome.external_id}: judge skipped ({outcome.skipped})")
    elif outcome.error:
        logger.warning(f"{outcome.external_id}: judge gave no verdict ({outcome.error}); stays needs_review")
    elif outcome.promoted:
        logger.info(f"{outcome.external_id}: judge score {outcome.score} -> searchable (verified_by=judge)")
    else:
        logger.info(f"{outcome.external_id}: judge score {outcome.score} "
                    f"(weakest: {outcome.weakest}) -> stays needs_review")
    if outcome.promoted:
        _refresh_passage_context(outcome.external_id)
    return None
