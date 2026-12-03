"""Analyze a capture_cite_scores.py output: score distributions, floor sweeps,
tiers, and — for gen-2 evalsets — MAP vs floor at the product's k=25.

The floor only removes a suffix of the score-ranked response, so every number
here is computed offline from one capture taken with the service's floor
zeroed. `scripts/cite_floor.py` holds the metric arithmetic; this script prints.

Sections:
- relevant vs irrelevant distributions (golden EN, non-EN smoke)
- DECISION ARM evalset sweep (flag-off: production's arm, the gated arm)
- INFORMATIONAL ARM evalset sweep (as-is; QA's experimental arm, not a gate)
- per-case list lengths at the shipped floor (where a floor costs MAP)
- golden-en macro P/R/F1 vs floor (uncapped and at k=25)
- band precision (the input to the floor rule)
- smoke targets per language

Usage:
    ./venv/bin/python -m scripts.analyze_cite_scores [capture.json]

The shipped floor was derived with this on 2026-12-03 from the Sonnet-parsed
qa corpus; see docs/research/2026-12-03-cite-floor-rederivation-sonnet.md.
"""
import json
import statistics
import sys
from pathlib import Path

from scripts.cite_floor import (
    BANDS, band_precision, case_table, map_at_floor, recall_at_floor,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CAP = Path(sys.argv[1]) if len(sys.argv) > 1 else (
    REPO_ROOT / "evaluation" / "results" / "cite-score-capture.json")

K = 25            # CITE_PRESET.maxResults: what a user sees
SHIPPED = 0.09    # the floor this change is deciding about
FLOORS = (0.0, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10, 0.12, 0.15, 0.20)

cap = json.load(open(CAP))
golden = cap["decision"]["golden"]
smoke = cap["decision"]["smoke"]


def dist(scores):
    if not scores:
        return "n=0"
    s = sorted(scores)
    n = len(s)
    q = lambda p: s[min(n - 1, int(p * n))]
    return (f"n={n} min={s[0]:.4f} p10={q(.1):.4f} p25={q(.25):.4f} "
            f"med={q(.5):.4f} p75={q(.75):.4f} p90={q(.9):.4f} max={s[-1]:.4f}")


def golden_sweep(floors, k=None):
    """Macro P/R/F1 on the gen-1 golden set (URL-slug relevance)."""
    for floor in floors:
        ps, rs = [], []
        for g in golden:
            docs = [d for d in g["docs"]
                    if d.get("raw_score") is not None and d["raw_score"] >= floor]
            kept = docs[:k] if k else docs
            tp = sum(1 for d in kept if d["relevant"])
            n_exp = len(set(g["expected_slugs"]))
            ps.append(tp / len(kept) if kept else 0.0)
            rs.append(tp / n_exp if n_exp else 0.0)
        p, r = sum(ps) / len(ps), sum(rs) / len(rs)
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        label = f"k={k}" if k else "uncapped"
        print(f"  floor={floor:<6} P={p * 100:5.1f} R={r * 100:5.1f} "
              f"F1={f1 * 100:5.1f}  ({label})")


def floor_sweep(cases):
    print(f"  {'floor':>6} {'MAP':>7} {'recall':>7} {'med docs':>9} {'min docs':>9}")
    for floor in FLOORS:
        lengths = [len(c["docs"]) if not c["docs"] else
                   sum(1 for d in c["docs"]
                       if d.get("raw_score") is not None and d["raw_score"] >= floor)
                   for c in cases]
        med = statistics.median(lengths) if lengths else 0
        print(f"  {floor:>6} {100 * map_at_floor(cases, floor, K):>7.1f} "
              f"{100 * recall_at_floor(cases, floor, K):>7.1f} "
              f"{med:>9.1f} {min(lengths) if lengths else 0:>9}")


def arm_section(label, arm):
    print(f"\n{label}")
    for name, cases in arm.get("evalsets", {}).items():
        print(f"\n  {name}  (MAP is over {sum(1 for c in cases if c['expected'])}"
              f"/{len(cases)} positive cases)")
        floor_sweep(cases)


print("GOLDEN (English cite, decision arm):")
rel = [d["raw_score"] for g in golden for d in g["docs"]
       if d["relevant"] and d.get("raw_score") is not None]
irr = [d["raw_score"] for g in golden for d in g["docs"]
       if not d["relevant"] and d.get("raw_score") is not None]
print(f"  relevant   {dist(rel)}")
print(f"  irrelevant {dist(irr)}")

langs = sorted({s["language"] for s in smoke})
for lang in langs:
    srel = [d["raw_score"] for s in smoke if s["language"] == lang
            for d in s["docs"] if d["relevant"] and d.get("raw_score") is not None]
    sirr = [d["raw_score"] for s in smoke if s["language"] == lang
            for d in s["docs"] if not d["relevant"] and d.get("raw_score") is not None]
    print(f"SMOKE {lang}: relevant {dist(srel)}")
    print(f"          irrelevant {dist(sirr)}")

arm_section("DECISION ARM (flag-off) — the constant is chosen here", cap["decision"])
arm_section("INFORMATIONAL ARM (as-is) — QA's experimental arm, not a gate",
            cap["informational"])

cite02 = cap["decision"]["evalsets"].get("evalset_cite_02")
if cite02:
    print(f"\ncite_02 decision arm — per-case list at floor {SHIPPED} (k={K}):")
    print(f"  {'case':<52} {'docs':>5} {'rel':>8} {'cut':>4}")
    for row in case_table(cite02, SHIPPED, K):
        print(f"  {row['id']:<52} {row['n_docs']:>5} "
              f"{row['relevant_retrieved']}/{row['relevant_attainable']:<6} "
              f"{row['relevant_cut']:>4}")

print("\nGolden EN floor sweep (uncapped):")
golden_sweep((0.0, 0.01, 0.02, 0.05, 0.09, 0.1, 0.2, 0.3, 0.5))
print("\nGolden EN floor sweep at the product's k=25:")
golden_sweep(FLOORS, k=K)

print("\nBand precision (golden EN, decision arm):")
rows = [d for g in golden for d in g["docs"]]
for band in band_precision(rows):
    p = "  n/a" if band["p"] is None else f"{100 * band['p']:5.1f}%"
    print(f"  [{band['lo']:.2f},{band['hi']:.2f})  n={band['n']:3d}  P={p}")

print("\nSmoke per-query target score and rank (decision arm):")
for s in smoke:
    scored = [(d["raw_score"], d["relevant"]) for d in s["docs"]
              if d.get("raw_score") is not None]
    tops = [score for score, rel_ in scored if rel_]
    rank = next((i + 1 for i, (_, rel_) in enumerate(scored) if rel_), None)
    if tops:
        print(f"  {s['id']} ({s['language']}): best={max(tops):.4f} rank={rank}")
    else:
        print(f"  {s['id']} ({s['language']}): TARGET MISSING")
