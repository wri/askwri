"""Capture raw rerank scores for cite-mode threshold derivation.

Replays the gen-1 golden cite set (11 queries) and the non-English smoke set
(16 queries) on the **decision arm**, and any number of gen-2 evalsets on both
arms, then records every returned document's raw rerank score
(`metadata.raw_score`) in response order.

The floor only removes a suffix of that ranked list, so one capture taken with
the service's floor zeroed determines the metric at every candidate floor; see
`scripts/cite_floor.py` and `scripts/analyze_cite_scores.py`.

The request carries the product's own `CITE_PRESET` (`PRODUCT_PARAMS`) so the
capture measures the pool users get, except `max_results`, which is widened to
100 so the floor, not the response cap, is what truncates a short list.
`rerank_candidates` stays at the product's 100: raising it would measure
documents no user can ever see.

Arms: `expansion: false` is the **decision arm** — production's arm,
deterministic, the only arm the QA gate measures, and exactly what
`EVAL_EXPANSION=off` sends. The as-is request is QA's default arm and is
captured for the record only; it is under active development, so it is never a
gate here.

Run with the service's CITE_LOGIT_FLOOR=0.0 (env override) so sub-floor scores
come back at all, and with DATABASE_URL set (corpus ids for
`missing_from_corpus`):

    ./scripts/with-remote-env.sh qa bash -c 'cd search-service &&
      CITE_LOGIT_FLOOR=0 ./venv/bin/python -m scripts.capture_cite_scores \
      --evalset ../evaluation/evalsets/evalset_cite_02.json \
      --out ../evaluation/results/cite-score-capture.json'

Evalset queries are sent as the bare `question`, which is what the eval harness
sends; the gen-1 golden set keeps its legacy `question + "Task: …"` text so its
band table stays comparable to the 2026-07-23 derivation.
"""
import argparse
import json
import os
import re
import time
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8000"
REPO_ROOT = Path(__file__).resolve().parents[2]

# The product's cite preset (src/config/retrieval.ts CITE_PRESET), which is
# what the gateway applies to every eval request.
PRODUCT_PARAMS = {
    "max_results": 100,           # widened from the product's 25: see docstring
    "vector_top_k": 500,
    "bm25_top_k": 500,
    "rerank_top_n": 500,
    "fusion_top_k": 500,
    "dense_weight": 0.5,
    "sparse_weight": 0.5,
}


def slug(url: str) -> str:
    """Mirror evaluation/lib/metrics.ts extractUrlSlug."""
    if not url:
        return ""
    s = url.lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    parts = [p for p in s.split("/") if p]
    last = parts[-1] if parts else ""
    last = last.split("?")[0]
    last = re.sub(r"\.(pdf|docx?|html?)$", "", last, flags=re.I)
    last = re.sub(r"[^a-z0-9\-]", "", last)
    return last.strip("_")


def query(text: str, *, expansion: bool = True, base: str = BASE) -> list:
    """One /query call on the requested arm; docs in response order."""
    body = {
        "query": text,
        "mode": "cite",
        "similarity_threshold": 0.0,
        "include_metadata": True,
        "rerank": True,
        **PRODUCT_PARAMS,
    }
    if not expansion:
        # The service's flag-off guard (app/understanding.py): byte-identical
        # to flags-off retrieval, which is what production and the gate run.
        body["expansion"] = False
    r = requests.post(f"{base}/query", json=body, timeout=600)
    r.raise_for_status()
    return r.json().get("docs", [])


def case_query(tc: dict, *, legacy: bool) -> str:
    """The gen-1 golden set was measured with its Task line; evalsets are not."""
    if legacy:
        return f"{tc['question']}\n\nTask: {tc['task_description']}"
    return tc["question"]


def load_corpus() -> set[str]:
    """External ids a user can retrieve — the harness's corpus set."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set — invoke via scripts/with-remote-env.sh qa <cmd>")
    import psycopg

    with psycopg.connect(url, sslmode="require", connect_timeout=20) as conn:
        conn.read_only = True
        rows = conn.execute(
            "SELECT external_id FROM documents WHERE status = 'searchable'").fetchall()
    return {r[0] for r in rows}


def capture_case(tc: dict, *, expansion: bool, corpus: set[str] | None = None) -> dict:
    """One evalset case -> the cite_floor case dict."""
    corpus = load_corpus() if corpus is None else corpus
    top = tc.get("expected_external_ids")
    if top is not None:
        # Present (even empty) wins; null means missing, as the harness's `??`
        # reads it — an empty list is a negative case, a null is not.
        expected = list(top)
    else:
        expected = list((tc.get("retrieval_ground_truth") or {})
                        .get("expected_external_ids") or [])
    t0 = time.time()
    docs = query(case_query(tc, legacy=False), expansion=expansion)
    expected_set = set(expected)
    return {
        "id": tc["id"],
        "query": tc["question"],
        "language": tc.get("source_language"),
        "expected": expected,
        "missing_from_corpus": [e for e in expected if e not in corpus],
        "n_docs": len(docs),
        "latency_ms": int((time.time() - t0) * 1000),
        "docs": [{
            "doc_id": d["doc_id"],
            "raw_score": (d.get("metadata") or {}).get("raw_score"),
            "relevant": d["doc_id"] in expected_set,
        } for d in docs],
    }


def capture_evalset(path: str, *, expansion: bool,
                    corpus: set[str] | None = None) -> list[dict]:
    """Fixture -> the list of case dicts for one arm (fixture order)."""
    corpus = load_corpus() if corpus is None else corpus
    fixture = json.load(open(path))
    cases = []
    for tc in fixture["test_cases"]:
        case = capture_case(tc, expansion=expansion, corpus=corpus)
        cases.append(case)
        print(f"  [{'as-is' if expansion else 'flag-off'}] {case['id']}: "
              f"{case['n_docs']} docs, "
              f"{sum(d['relevant'] for d in case['docs'])}/{len(case['expected'])} expected",
              flush=True)
    return cases


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--evalset", action="append", required=True,
                    help="gen-2 evalset fixture; repeatable")
    ap.add_argument("--out", default=str(REPO_ROOT / "evaluation" / "results"
                                         / "cite-score-capture.json"))
    args = ap.parse_args(argv)

    corpus = load_corpus()
    capture = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "base": BASE,
        "params": dict(PRODUCT_PARAMS),
        "corpus": {"searchable": len(corpus)},
        "decision": {"golden": [], "smoke": [], "evalsets": {}},
        "informational": {"evalsets": {}},
    }

    golden = json.load(open(REPO_ROOT / "evaluation" / "golden-dataset.json"))
    smoke = json.load(open(REPO_ROOT / "evaluation" / "non-english-smoke.json"))

    print("decision arm (flag-off) — golden cite set:")
    for tc in golden["test_cases"]:
        t0 = time.time()
        docs = query(case_query(tc, legacy=True), expansion=False)
        expected_slugs = [slug(u) for u in tc["expected_urls"]]
        rows = []
        for d in docs:
            u = (d.get("metadata") or {}).get("url") or ""
            rows.append({
                "doc_id": d["doc_id"],
                "slug": slug(u),
                "raw_score": (d.get("metadata") or {}).get("raw_score"),
                "relevant": slug(u) in expected_slugs,
            })
        found = {r["slug"] for r in rows if r["relevant"]}
        capture["decision"]["golden"].append({
            "id": tc["id"],
            "expected_slugs": expected_slugs,
            "n_docs": len(rows),
            "missing_from_candidates": [s for s in expected_slugs if s not in found],
            "latency_ms": int((time.time() - t0) * 1000),
            "docs": rows,
        })
        print(f"  {tc['id']}: {len(rows)} docs, "
              f"{len(found)}/{len(set(expected_slugs))} expected present", flush=True)

    print("decision arm (flag-off) — non-English smoke:")
    for sq in smoke["queries"]:
        t0 = time.time()
        docs = query(sq["query"], expansion=False)
        rows = [{
            "doc_id": d["doc_id"],
            "raw_score": (d.get("metadata") or {}).get("raw_score"),
            "relevant": d["doc_id"] in sq["target_doc_ids"],
        } for d in docs]
        capture["decision"]["smoke"].append({
            "id": sq["id"],
            "language": sq["language"],
            "n_docs": len(rows),
            "target_present": any(r["relevant"] for r in rows),
            "latency_ms": int((time.time() - t0) * 1000),
            "docs": rows,
        })
        print(f"  {sq['id']} ({sq['language']}): {len(rows)} docs, "
              f"target_present={any(r['relevant'] for r in rows)}", flush=True)

    for path in args.evalset:
        name = Path(path).stem
        print(f"decision arm (flag-off) — {name}:")
        capture["decision"]["evalsets"][name] = capture_evalset(
            path, expansion=False, corpus=corpus)
        print(f"informational arm (as-is) — {name}:")
        capture["informational"]["evalsets"][name] = capture_evalset(
            path, expansion=True, corpus=corpus)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    json.dump(capture, open(out, "w"))
    print(f"saved {out}")


if __name__ == "__main__":
    main()
