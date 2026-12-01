"""Per-document loss report for the text an environment already stores.

Read-only: SELECTs from the database and GETs PDFs from S3; no API calls, no
writes. For every non-withdrawn document with stored text it scores EVERY PDF
page (a page the parser dropped entirely scores as empty) against the page's
own text layer with score_text_layer.py, then aggregates per document.

Why not score_qa_text.py: that covers only the hard set, builds pages only from
stored text (a dropped page is never scored), and with one candidate
score_text_layer.py's 'suspect' rule (best candidate under 80%) flags exactly
the pages this report exists to find. Here suspect pages are counted, not hidden.

Outputs in <out_dir>:
  documents.csv  one row per document: status, language, backend, pages,
                 scored pages, numbers kept (token-weighted), pages under 50%
                 and 90%, empty pages, suspect pages, chart placeholders
  summary.md     by status x language, and the re-parse set + page count +
                 OpenRouter cost at several thresholds

Run (venv with psycopg[binary], boto3, pypdf, pypdfium2):
  ./scripts/with-remote-env.sh production <venv>/bin/python \
      evaluation/parser-eval/score_stored_corpus.py <pdf_dir> <out_dir> --bucket <bucket>

Caveats, repeated in summary.md: a text layer can hold invisible text, which
inflates the reference (research 2026-11-26 §3), so 'suspect' pages (under 80%
kept) must be checked by eye before the parser is blamed. Damaged layers
(replacement/private-use characters) are excluded. documents.csv lists
document ids: keep it out of the repository.
"""
import argparse
import collections
import csv
import json
import os
import pathlib
import re
import subprocess
import sys

import boto3
import psycopg
from pypdf import PdfReader, PdfWriter

HERE = pathlib.Path(__file__).resolve().parent
PLACEHOLDER = re.compile(r"!\[img-\d+\.\w+\]")
USD_PER_PAGE = {"ordinary": 18.52 / 1000, "dense": 23 / 1000}   # research §7.2 / §2
THRESHOLDS = (0.80, 0.90, 0.95, 0.98)

ap = argparse.ArgumentParser()
ap.add_argument("pdf_dir", type=pathlib.Path)
ap.add_argument("out_dir", type=pathlib.Path)
ap.add_argument("--bucket", required=True)
ap.add_argument("--limit", type=int, help="first N documents only (smoke run)")
a = ap.parse_args()
a.pdf_dir.mkdir(parents=True, exist_ok=True)
set_dir = a.out_dir / "set"
(set_dir / "source-pages").mkdir(parents=True, exist_ok=True)
stored = set_dir / "stored"
stored.mkdir(exist_ok=True)

with psycopg.connect(os.environ["DATABASE_URL"], sslmode="require", connect_timeout=20) as conn:
    conn.read_only = True
    docs = conn.execute(
        """SELECT d.external_id, d.s3_key, d.status, coalesce(d.language, '??'),
                  t.parse_backend, t.parse_model, t.full_text, t.page_boundaries
           FROM documents d JOIN document_texts t ON t.document_id = d.id
           WHERE d.status <> 'withdrawn' AND d.s3_key IS NOT NULL
           ORDER BY d.external_id""").fetchall()
if a.limit:
    docs = docs[:a.limit]

s3 = boto3.client("s3")
meta, manifest = {}, {"prompt": "unused (scoring only)", "documents": []}
for ext, key, status, lang, backend, model, full, bounds in docs:
    pdf_path = a.pdf_dir / f"{ext}.pdf"
    if not pdf_path.exists():
        try:
            pdf_path.write_bytes(s3.get_object(Bucket=a.bucket, Key=key)["Body"].read())
        except s3.exceptions.NoSuchKey:
            print(f"{ext}: PDF missing in S3, skipped", flush=True)
            continue
    try:
        reader = PdfReader(str(pdf_path))
        n_pages = len(reader.pages)
    except Exception as e:  # noqa: BLE001: report and move on; one bad file must not stop the run
        print(f"{ext}: unreadable PDF ({type(e).__name__}), skipped", flush=True)
        continue
    per_page, cursor = {}, 0
    for b in bounds or []:
        n, end = int(b["page"]), int(b["end_pos"])
        per_page[n], cursor = full[cursor:end].strip(), end
    pages = []
    for n in range(1, n_pages + 1):
        ident = f"{ext}--p{n}"
        src = set_dir / "source-pages" / f"{ident}.pdf"
        if not src.exists():
            w = PdfWriter()
            w.add_page(reader.pages[n - 1])
            with open(src, "wb") as f:
                w.write(f)
        if per_page.get(n):
            (stored / f"{ident}.md").write_text(per_page[n])
        pages.append(n)
    lang_code = (lang or "??").split("-")[0].lower()
    manifest["documents"].append({"id": ext, "actual_language": lang_code,
                                  "declared_language": lang, "selected_pdf_pages": pages})
    meta[ext] = {"status": status, "language": lang_code, "backend": backend, "model": model,
                 "pages": len(pages), "placeholders": len(PLACEHOLDER.findall(full or ""))}
    print(f"{ext}: {len(pages)} pages", flush=True)

(set_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False))
print("scoring every page against its text layer ...", flush=True)
subprocess.run([sys.executable, str(HERE / "score_text_layer.py"), str(set_dir), str(stored)],
               check=True, stdout=subprocess.DEVNULL)
rows = json.loads((set_dir / "text-layer-scores.json").read_text())

agg = collections.defaultdict(lambda: {"ref": 0, "kept": 0.0, "scored": 0, "lt50": 0,
                                       "lt90": 0, "suspect": 0, "empty": 0})
for r in rows:
    ext = r["page"].rsplit("--p", 1)[0]
    g = agg[ext]
    if r["damaged_ref"] is True or r["ref_numbers"] < 5 or r["num_recall"] is None:
        # An unscorable page can still be an empty one; count it before skipping.
        g["empty"] += bool(r["missing_output"])
        continue
    g["scored"] += 1
    g["ref"] += r["ref_numbers"]
    g["kept"] += r["num_recall"] * r["ref_numbers"]
    g["lt50"] += r["num_recall"] < 0.5
    g["lt90"] += r["num_recall"] < 0.9
    g["empty"] += bool(r["missing_output"])
    g["suspect"] += isinstance(r["damaged_ref"], str)

out_rows = []
for ext, m in meta.items():
    g = agg[ext]
    keep = g["kept"] / g["ref"] if g["ref"] else None
    out_rows.append({"external_id": ext, **m, "scored_pages": g["scored"], "ref_numbers": g["ref"],
                     "numbers_kept": None if keep is None else round(keep, 4),
                     "pages_lt50": g["lt50"], "pages_lt90": g["lt90"],
                     "pages_empty": g["empty"], "pages_suspect": g["suspect"]})
with open(a.out_dir / "documents.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(out_rows[0]))
    w.writeheader()
    w.writerows(out_rows)


def pct(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"


def weighted(rs):
    ref = sum(x["ref_numbers"] for x in rs)
    return sum((x["numbers_kept"] or 0) * x["ref_numbers"] for x in rs) / ref if ref else None


lines = ["# Stored-text loss report", "",
         f"{len(out_rows)} documents, {sum(r['pages'] for r in out_rows)} pages, "
         f"{sum(r['scored_pages'] for r in out_rows)} scored (>= 5 numbers in the text layer, "
         f"layer undamaged). Numbers kept overall: {pct(weighted(out_rows))}.", "",
         "Caveat: invisible text in a layer inflates the reference; 'suspect' pages "
         "(under 80% kept) must be checked by eye before blaming the parser.", "",
         "## By status and language (token-weighted numbers kept)", "",
         "| status | language | docs | pages | numbers kept | pages <50% | empty pages | suspect | placeholders |",
         "|---|---|---|---|---|---|---|---|---|"]
groups = collections.defaultdict(list)
for r in out_rows:
    groups[(r["status"], r["language"])].append(r)
for (st, lg), rs in sorted(groups.items()):
    lines.append(f"| {st} | {lg} | {len(rs)} | {sum(x['pages'] for x in rs)} | {pct(weighted(rs))} | "
                 f"{sum(x['pages_lt50'] for x in rs)} | {sum(x['pages_empty'] for x in rs)} | "
                 f"{sum(x['pages_suspect'] for x in rs)} | {sum(x['placeholders'] for x in rs)} |")

lines += ["", "## Distribution of documents by numbers kept", "",
          "| numbers kept | docs |", "|---|---|"]
bins = [(0.98, 1.01, ">= 98%"), (0.95, 0.98, "95-98%"), (0.90, 0.95, "90-95%"),
        (0.80, 0.90, "80-90%"), (0.0, 0.80, "< 80%")]
for lo, hi, label in bins:
    lines.append(f"| {label} | {sum(1 for r in out_rows if r['numbers_kept'] is not None and lo <= r['numbers_kept'] < hi)} |")
lines.append(f"| not scorable (< 5 numbers on every page) | {sum(1 for r in out_rows if r['numbers_kept'] is None)} |")

lines += ["", "## Re-parse set by threshold (documents keeping fewer numbers than T)", "",
          "| T | scope | docs | pages | OpenRouter $ (ordinary-dense rate) |", "|---|---|---|---|---|"]
for t in THRESHOLDS:
    for scope in ("searchable", "all"):
        rs = [r for r in out_rows if r["numbers_kept"] is not None and r["numbers_kept"] < t
              and (scope == "all" or r["status"] == "searchable")]
        p = sum(r["pages"] for r in rs)
        lines.append(f"| {t:.2f} | {scope} | {len(rs)} | {p} | "
                     f"${p * USD_PER_PAGE['ordinary']:,.0f}-{p * USD_PER_PAGE['dense']:,.0f} |")
all_pages = sum(r["pages"] for r in out_rows)
lines += ["", f"Full re-parse of all {all_pages} pages: "
          f"${all_pages * USD_PER_PAGE['ordinary']:,.0f}-{all_pages * USD_PER_PAGE['dense']:,.0f} (OpenRouter)."]
(a.out_dir / "summary.md").write_text("\n".join(lines) + "\n")
print((a.out_dir / "summary.md").read_text())
