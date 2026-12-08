"""Calibrate the metadata judge on human-reviewed production documents.

collect  Read-only against a deployed database, with WRI's OpenRouter key.
         Judges (a) every document a person promoted needs_review -> searchable,
         against what the LLM had extracted, labelled by what the person then
         corrected, and (b) the current needs_review backlog. Writes one JSON
         line per (document, model); re-running resumes where it stopped.

report   Offline. Reads that JSONL and writes <out>.json and <out>.md: the
         threshold curve, per-field reliability, the recommended threshold (the
         lowest with doc-level error <= the budget) and the backlog forecast,
         with the spec's stop rule applied.

  ./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production \\
      bash -c 'cd search-service && ./venv/bin/python -m worker.judge_calibrate collect \\
      --models typesafe/jev-1.14,cloudflare/clef-flash --out ../evaluation/judge/collect.jsonl'
  cd search-service && ./venv/bin/python -m worker.judge_calibrate report \\
      ../evaluation/judge/collect.jsonl --out ../evaluation/judge/calibration-<date>

Spec: docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md §5
"""
import argparse
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from worker.judge import (FIELDS, JudgeError, JudgeUnavailable, build_questions, doc_score,
                          parse_answers, redact_pii)

logger = logging.getLogger(__name__)

# Admin edits audit camelCase keys (documentsAdmin.updateDocumentFields).
SNAKE_TO_CAMEL = {"title": "title", "title_en": "titleEn", "authors": "authors", "doi": "doi",
                  "year_published": "yearPublished", "article_type": "articleType",
                  "wri_primary_office": "wriPrimaryOffice"}
ERROR_BUDGET = 0.10
MIN_CLEARED = 20                 # never recommend a threshold resting on a handful of docs
MIN_BACKLOG_CLEARANCE = 0.20     # spec §5.2 stop rule
MIN_WRONG_DOCS = 30              # spec §5.1: fewer means the labelled set is too thin


@dataclass
class AuditRow:
    source: str
    action: str
    at: datetime
    before: dict | None
    after: dict | None


def _norm(value):
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def reconstruct(current: dict, provenance: dict, audit: list[AuditRow]) -> dict | None:
    """-> {"values": {field: LLM value}, "wrong": {field: bool}}; None if never promoted."""
    promos = [r.at for r in audit
              if r.source == "human" and r.action == "lifecycle"
              and (r.before or {}).get("status") == "needs_review"
              and (r.after or {}).get("status") == "searchable"]
    if not promos:
        return None
    promo_at = min(promos)
    rows = sorted(audit, key=lambda r: r.at)
    values, wrong = {}, {}
    for f in FIELDS:
        if provenance.get(f) == "external":
            continue
        camel = SNAKE_TO_CAMEL[f]
        extracted = [r.after[f] for r in rows
                     if r.source == "system" and r.action == "update"
                     and r.at < promo_at and f in (r.after or {})]
        edits = [r for r in rows if r.source == "human" and r.action == "update"
                 and camel in (r.after or {})]
        before_promo = [r for r in edits if r.at <= promo_at]
        if extracted:
            llm = extracted[-1]
        elif edits:
            llm = (edits[0].before or {}).get(camel)
        else:
            llm = current.get(f)
        values[f] = llm
        wrong[f] = bool(before_promo) and _norm(before_promo[-1].after[camel]) != _norm(llm)
    return {"values": values, "wrong": wrong}


def judged_wrong(wrong: dict, questions: dict) -> dict:
    """The wrong-labels for the fields actually asked. A person's correction to a
    field the judge was not asked about is not a judge error."""
    return {f: v for f, v in wrong.items() if f in questions}


def curve(cases: list[dict], thresholds) -> list[dict]:
    """cases: {"score": float|None, "wrong": bool}. None scores count in the
    denominator of nothing (no verdict = not cleared, not judged)."""
    judged = [c for c in cases if c["score"] is not None]
    rows = []
    for t in thresholds:
        cleared = [c for c in judged if c["score"] >= t]
        errors = sum(1 for c in cleared if c["wrong"])
        rows.append({"t": t, "cleared": len(cleared),
                     "clearance": len(cleared) / len(judged) if judged else 0.0,
                     "errors": errors,
                     "error_rate": errors / len(cleared) if cleared else None})
    return rows


def recommend(rows: list[dict], budget: float = ERROR_BUDGET,
              min_cleared: int = MIN_CLEARED) -> dict | None:
    for row in sorted(rows, key=lambda r: r["t"]):
        if row["cleared"] >= min_cleared and row["error_rate"] is not None \
                and row["error_rate"] <= budget:
            return row
    return None


def field_reliability(lines: list[dict]) -> dict:
    """field -> probability bucket -> {"n", "wrong"}."""
    out: dict = {}
    for line in lines:
        for f, p in line["ps"].items():
            lo = min(int(p * 10), 9) / 10
            bucket = f"{lo:.1f}-{lo + 0.1:.1f}"
            cell = out.setdefault(f, {}).setdefault(bucket, {"n": 0, "wrong": 0})
            cell["n"] += 1
            cell["wrong"] += 1 if line["wrong"].get(f) else 0
    return out


# --- collect (DB + network) -------------------------------------------------

_DOC_SQL = """SELECT title, title_en, authors, doi, year_published, article_type,
                     wri_primary_office, metadata_source,
                     (SELECT full_text FROM document_texts t WHERE t.document_id = d.id)
              FROM documents d WHERE id = %s"""


def _valid_lines(path: Path) -> list[dict]:
    """Parsed lines; a killed collect can leave a fragment with no newline, and the
    resumed run then appends onto it, so one line may not parse."""
    out = []
    for raw in path.read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def _done_keys(out: Path) -> set:
    if not out.exists():
        return set()
    return {(line["set"], line["document_id"], line["model"]) for line in _valid_lines(out)}


def _judge(state, questions, model):
    from worker import judge_client
    try:
        body = judge_client.ask(state, questions, model=model)
        ps = parse_answers(body, list(questions))
        return {"ps": ps, "score": doc_score(ps), "served": body["model"], "error": None}
    except JudgeUnavailable:
        raise           # no key: abort the run instead of pinning every row to no-verdict
    except JudgeError as exc:
        return {"ps": {}, "score": None, "served": None, "error": str(exc)[:300]}


def collect(models: list[str], out: Path) -> None:
    from app.config import get_settings
    from app.db import get_pool
    from worker.stages.parse import _office_vocabulary

    settings = get_settings()
    done = _done_keys(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # A killed run can leave a partial final line; appending straight after it would
    # glue the next record on and silently lose it on every resume.
    if out.exists() and out.stat().st_size and not out.read_bytes().endswith(b"\n"):
        with out.open("a") as fh:
            fh.write("\n")
    with get_pool().connection() as conn, out.open("a") as fh:
        # shortcut: this isolation is per-transaction, so it lapses if a later edit
        # adds a mid-run commit() (each new transaction would not be read-only).
        conn.execute("SET TRANSACTION READ ONLY")
        vocab = _office_vocabulary(conn)
        calibration_ids = [r[0] for r in conn.execute(
            """SELECT DISTINCT entity_id FROM audit_log
               WHERE source = 'human' AND action = 'lifecycle' AND entity_type = 'document'
                 AND before->>'status' = 'needs_review' AND after->>'status' = 'searchable'
               ORDER BY entity_id""").fetchall()]
        backlog_ids = [r[0] for r in conn.execute(
            """SELECT id FROM documents
               WHERE status = 'needs_review' AND COALESCE(extraction_confidence, 0) >= 0.7
               ORDER BY created_at""").fetchall()]
        logger.info("calibration set %d docs, backlog %d docs, models %s",
                    len(calibration_ids), len(backlog_ids), models)

        for set_name, ids in (("calibration", calibration_ids), ("backlog", backlog_ids)):
            for doc_id in ids:
                row = conn.execute(_DOC_SQL, (doc_id,)).fetchone()
                if row is None or not (row[8] or "").strip():
                    continue
                current = dict(zip(FIELDS, row[:7]))
                provenance = row[7] or {}
                if set_name == "calibration":
                    audit = [AuditRow(*r) for r in conn.execute(
                        """SELECT source, action, at, before, after FROM audit_log
                           WHERE entity_type = 'document' AND entity_id = %s""",
                        (doc_id,)).fetchall()]
                    case = reconstruct(current, provenance, audit)
                    if case is None:
                        continue
                    # Judge exactly the fields that were LLM output at review time.
                    questions, _ = build_questions(case["values"], {}, vocab)
                    questions = {f: q for f, q in questions.items() if f in case["values"]}
                    wrong = judged_wrong(case["wrong"], questions)
                else:
                    questions, _ = build_questions(current, provenance, vocab)
                    wrong = {}
                state = {"document_text": redact_pii(row[8][: settings.judge_text_chars])}
                for model in models:
                    if (set_name, str(doc_id), model) in done:
                        continue
                    result = _judge(state, questions, model) if questions else \
                        {"ps": {}, "score": None, "served": None, "error": None,
                         "skipped": "nothing to judge"}
                    fh.write(json.dumps({
                        "set": set_name, "document_id": str(doc_id), "model": model,
                        **result, "wrong": wrong, "doc_wrong": any(wrong.values()),
                    }) + "\n")
                    fh.flush()


# --- report (offline) -------------------------------------------------------

def report(jsonl: Path, out_prefix: Path) -> dict:
    lines = _valid_lines(jsonl)
    thresholds = [round(0.3 + i * 0.01, 2) for i in range(70)]
    result = {"error_budget": ERROR_BUDGET, "min_cleared": MIN_CLEARED, "models": {}}
    for model in sorted({line["model"] for line in lines}):
        cal = [line for line in lines if line["model"] == model and line["set"] == "calibration"]
        backlog = [line for line in lines if line["model"] == model and line["set"] == "backlog"]
        cases = [{"score": line["score"], "wrong": line["doc_wrong"]} for line in cal]
        rows = curve(cases, thresholds)
        rec = recommend(rows)
        judged_backlog = [line for line in backlog if line["score"] is not None]
        forecast = None
        if rec:
            cleared = sum(1 for line in judged_backlog if line["score"] >= rec["t"])
            # The stop rule is about the whole backlog: dividing by the judged
            # survivors would let an unanswered chunk inflate the clearance.
            forecast = {"threshold": rec["t"], "would_promote": cleared,
                        "backlog_documents": len(backlog),
                        "backlog_judged": len(judged_backlog),
                        "clearance": cleared / len(backlog) if backlog else 0.0}
        wrong_docs = sum(1 for c in cases if c["wrong"])
        enough = wrong_docs >= MIN_WRONG_DOCS
        result["models"][model] = {
            "calibration_docs": len(cal),
            "calibration_errors": sum(1 for line in cal if line["error"]),
            "wrong_docs": wrong_docs,
            "enough_labels": enough,
            "recommended_provisional": not enough,
            "curve": rows,
            "recommended": rec,
            "field_reliability": field_reliability([line for line in cal if line["ps"]]),
            "backlog_errors": sum(1 for line in backlog if line["error"]),
            "forecast": forecast,
            "passes_stop_rule": bool(forecast and forecast["clearance"] >= MIN_BACKLOG_CLEARANCE),
        }
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    Path(f"{out_prefix}.json").write_text(json.dumps(result, indent=2) + "\n")
    Path(f"{out_prefix}.md").write_text(_markdown(result))
    return result


def _pct(x):
    return "—" if x is None else f"{x * 100:.1f}%"


def _markdown(result: dict) -> str:
    out = ["# Metadata judge calibration", "",
           f"Error budget {_pct(result['error_budget'])} of promoted documents with at least "
           f"one wrong extracted field; a threshold needs >= {result['min_cleared']} cleared "
           "calibration documents to be recommended.", ""]
    for model, m in result["models"].items():
        rec, fc = m["recommended"], m["forecast"]
        out += [f"## {model}", "",
                f"- Calibration documents: {m['calibration_docs']} "
                f"({m['wrong_docs']} with a human correction; no verdict on {m['calibration_errors']})",
                f"- Enough labels (>= {MIN_WRONG_DOCS} wrong docs): {'yes' if m['enough_labels'] else 'NO'}",
                f"- Recommended threshold: {rec['t'] if rec else 'none meets the budget'}"
                + (f" (clears {_pct(rec['clearance'])}, error {_pct(rec['error_rate'])})" if rec else "")
                + (" — provisional, labels insufficient" if m.get("recommended_provisional") else ""),
                f"- Backlog forecast: would promote {fc['would_promote']} of "
                f"{fc['backlog_documents']} backlog documents ({_pct(fc['clearance'])}); "
                f"{fc['backlog_judged']} of {fc['backlog_documents']} judged"
                if fc else "- Backlog forecast: —",
                f"- Stop rule (>= {_pct(MIN_BACKLOG_CLEARANCE)} of backlog): "
                f"{'PASS' if m['passes_stop_rule'] else 'FAIL'}", "",
                "| T | cleared | clearance | errors | error rate |", "|---|---|---|---|---|"]
        for row in m["curve"]:
            if round(row["t"] * 100) % 5 == 0:
                out.append(f"| {row['t']:.2f} | {row['cleared']} | {_pct(row['clearance'])} "
                           f"| {row['errors']} | {_pct(row['error_rate'])} |")
        out += ["", "| field | bucket | n | wrong |", "|---|---|---|---|"]
        for f, buckets in sorted(m["field_reliability"].items()):
            for bucket, cell in sorted(buckets.items()):
                out.append(f"| {f} | {bucket} | {cell['n']} | {cell['wrong']} |")
        out.append("")
    return "\n".join(out) + "\n"


def _build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--models", required=True, type=lambda v: [m.strip() for m in v.split(",") if m.strip()])
    c.add_argument("--out", required=True, type=Path)
    r = sub.add_parser("report")
    r.add_argument("jsonl", type=Path)
    r.add_argument("--out", required=True, type=Path)
    return parser


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    args = _build_parser().parse_args()
    if args.cmd == "collect":
        collect(args.models, args.out)
    else:
        summary = report(args.jsonl, args.out)
        for model, m in summary["models"].items():
            print(model, "recommended:", m["recommended"], "forecast:", m["forecast"],
                  "stop rule:", "PASS" if m["passes_stop_rule"] else "FAIL")
