# Research: how much the Mistral-parsed production corpus lost

**Date:** 2026-12-01. **Question:** if production's existing Mistral-parsed documents are left as they are (with Sonnet 5.5 parsing only new and changed documents), how much content is missing from search, and where? **Method:** `evaluation/parser-eval/score_stored_corpus.py` run read-only against production. No API calls, no writes. **Plan:** `docs/superpowers/plans/2026-12-01-parse-sonnet-openrouter.md`, Part 1.

## Answer

The loss is **widespread, and it is mostly charts.**

- Production keeps about **88% of the numbers printed in its PDFs** (conservative estimate; the raw figure is 85.2%).
- Only **159 of 619 documents keep 98% or more**.
- **2,323 pages**, 1,370 of them in searchable documents, lost at least half their numbers on a page where Mistral wrote an `![img-N.jpeg]` placeholder in place of a chart. Those pages lost the chart's labels, series names and values.
- **Chinese is worst:** searchable zh documents keep 76.7%.

What this means for search, by inference (no retrieval experiment has been run):
- Topic-level findability is probably intact, because prose is near-verbatim.
- Questions about figures, tables and chart values lose keyword recall.
- Answer mode can cite a misread value. Example: "1.2 e-buses" became "1:2 e-buses" (below).

## What was measured

Not every page was measured. Each page of every non-withdrawn production document was **attempted** — including pages Mistral dropped entirely (a dropped page scores as empty) — by comparing the page's stored text (split by `page_boundaries`) with that page's own PDF text layer, using `score_text_layer.py`'s number matching. But the scorer **excludes** pages with fewer than 5 reference numbers in the layer, pages whose layer is damaged, and pages whose recall could not be computed; a dropped page among those excluded counts as nothing in the figures below.

- 619 documents, 30,687 pages.
- 24,009 pages are scorable: at least 5 numbers in the layer, the layer undamaged, and recall computable. The other 6,678 pages (22%) are unmeasured. Two documents have no scorable page.
- No document was skipped: every PDF was present in S3 and readable.

## Results

### Raw and conservative

The text layer is an imperfect reference. Some layers are font-encoded gibberish that the scorer's damage filter does not catch, and some carry text nobody can see.

- **Real loss:** low pages *with* a chart placeholder. Two pages checked by eye were genuine losses.
- **Mostly reference artifacts:** low pages *without* a placeholder. Three pages checked by eye were broken text layers or layout text.

So the **conservative** figures below exclude all 528 low-recall (under 80%) pages without a placeholder, giving Mistral the benefit of the doubt.

| | Raw | Conservative |
|---|---|---|
| Numbers kept, all documents | 85.2% | **87.8%** |
| Numbers lost on pages with a chart placeholder (recall under 80%) | 99,560 | 99,560 |
| Numbers lost on pages without a placeholder (recall under 80%) | 28,144 | excluded |

### By status and language (conservative)

| Status | Language | Docs | Numbers kept |
|---|---|---|---|
| searchable | en | 207 | 86.6% |
| searchable | zh | 53 | **76.7%** |
| searchable | es | 15 | 89.0% |
| searchable | pt | 3 | 88.0% |
| searchable | id | 1 | 96.1% |
| needs_review | en | 300 | 91.7% |
| needs_review | zh | 29 | 81.2% |
| needs_review | es | 5 | 71.6% |
| needs_review | pt | 3 | 91.6% |

(Raw table with page counts, empty pages, suspect pages and placeholder counts: `summary.md` in the run's output directory.)

### Distribution of documents (conservative)

| Numbers kept | Documents |
|---|---|
| ≥ 98% | 159 |
| 95–98% | 81 |
| 90–95% | 128 |
| 80–90% | 148 |
| < 80% | 100 |

### Checked by eye

| Page | Recall | Placeholder | Finding |
|---|---|---|---|
| `2014_chengdu-private-vehicle-strategies` p10 (zh, searchable) | 9% | yes | **Real.** Three charts became placeholders. Every city name, parking price, fine and vehicle-growth figure is gone. |
| `2022_decarbonizing-hong-kongs-roads…` p9 (en, searchable) | < 50% | yes | **Real.** The TCO chart's units, cost categories and values are gone. The same page also shows a misread: the layer's "1.2 e-buses" became "1:2 e-buses". |
| `41 n4b_full_text_lowrez` p143 (en) | 20% | no | **Artifact.** Mistral's Malawi table is correct; the text layer is font-encoded gibberish. |
| `2015_low-carbon-planning…` p75 (zh) | 6% | no | **Artifact.** Mistral's Chinese is correct; the layer's glyph mapping is broken. |
| `164A shifting_the_power` p6 (en) | 13% | no | **Artifact.** Mistral is correct; the "missing" numbers are layout and sidebar text. |

## Re-parse options (conservative figures, OpenRouter at $18.52–23 per 1,000 pages)

| Option | Documents | Pages | Cost |
|---|---|---|---|
| Searchable documents under 80% | 58 | 3,505 | $65–81 |
| Searchable under 90% | 139 | 8,767 | $162–202 |
| Searchable under 95% | 196 | 11,718 | $217–270 |
| Searchable under 98% | 232 | 13,319 | $247–306 |
| **All searchable documents** | **279** | **15,057** | **$279–346** |
| All documents under 95% | 376 | 20,442 | $379–470 |
| Everything | 619 | 30,687 | $568–706 |

Thresholds save little once most searchable documents are below them. "All searchable" costs about $30–40 more than "searchable under 98%", and it leaves every document users can see on one parser. The `needs_review` documents are not visible in search; re-parsing them when they are promoted costs the same, just later.

The Batch API would halve these figures. At about 15,000 pages that saves roughly $140–175, which is less than the extra tooling costs to build and run.

## Limits

- **Extraction, not retrieval or answers.** No retrieval or answer experiment has been run. The search impact above is inference.
- **Numbers only.** The text-layer reference sees which numbers are printed, not table structure or reading order. Prose is not scored here; the 26 November research found Mistral's prose near-verbatim.
- **Conservative exclusion.** Some excluded no-placeholder pages are probably real losses (garbled tables), and some placeholder pages with low recall may also carry hidden layer text. Five pages were checked by eye; the 528 / 3,981 split is automatic.
- **Single snapshot** of production on 2026-12-01.

## Reproduce

```bash
./scripts/with-remote-env.sh production <venv>/bin/python evaluation/parser-eval/score_stored_corpus.py \
  ~/askwri-pdfs ~/askwri-loss-production-2026-12 --bucket askwri-data
```

`documents.csv` (per-document rows, with document ids) stays out of the repository. The conservative re-aggregation keeps a page unless its recall is under 80% **and** its stored text has no `![img-N.*]` placeholder.
