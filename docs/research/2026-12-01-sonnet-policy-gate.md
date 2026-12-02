# Quality gate: the production Sonnet parse policy (p2)

Date: 2026-12-01. Branch: `feat/parse-sonnet-openrouter`. Run by the migration's
plan (`docs/superpowers/plans/2026-12-01-parse-sonnet-openrouter.md`, Task 11) to
prove the shipped policy through the shipped code before any Batch spend.

## What was measured

`evaluation/parser-eval/run_adapter.py` imports `search-service/worker/parsing/`,
so the prompt, `MAX_TOKENS=24000`, effort `high`, adaptive thinking (no `thinking`
field, no `temperature`), the OpenRouter routing pin, normalization, page
validation and the page split are exactly what the worker and the Batch rebuild
send. Nothing is re-implemented in the harness.

| Stage | Set | Pages | Transport | Cost |
|---|---|---|---|---|
| 1 | `parser-comparison-2026-11-26-v2refs` (frozen reference) | 8 | OpenRouter and Anthropic | $0.13 + ~$0.09 |
| 2 | `parser-comparison-2026-11-26-hard` | 27 | Anthropic (the Batch transport) | ~$0.62 |
| 3 | `parser-comparison-2026-12-01-ordinary` | 98 | Anthropic | $1.86 |

Stage 3 used 98 of the 100 sample pages: the selection's document
`2021_mexico-frontrunners-creating-safe-affordable-and_6429` (2 pages) is no
longer in the production corpus, and one missing PDF
(`2023_electric-school-bus-us-market-study-and-buyers_5598`, 1 page) was
downloaded read-only from S3. The 98 pages span en/es/id/pt/zh.

Stages 2 and 3 were run on the Anthropic Messages API rather than OpenRouter:
that is the transport the one-time Batch rebuild uses, so the bars describe the
text that will actually be written. Transport parity was established in stage 1,
so the two paths are known to agree.

## Results (policy `p2`, fingerprint `3c6bf9359a57d298`)

| Measure | Bar | Result |
|---|---|---|
| Reference prose edits / 5,600 chars | ≤ 2 | **0** (both transports) |
| Reference cells / 96 | 96 | **96/96** (both transports) |
| Ordinary-98 numbers kept | ≥ 99.8% | **99.9%** |
| Hard-27 numbers kept | ≥ 99.8% | **99.8%** |
| Reference numbers kept | — | 100.0% (both) |
| Outputs with HTML tables | 0 | **0** |
| Outputs with wrapping fences or preamble | 0 | **0** |
| `status == "error"` | 0 | **0** (8 + 27 + 98 pages) |
| $ per 1,000 ordinary pages | recorded | **$18.99** direct API (Batch halves it) |
| Transport parity, reference 8 | cells equal, prose ≤ 2, numbers within 0.5 pt, median output within 15% | **all four pass**: 96 = 96, 0 = 0, 1.000 = 1.000, median 1,729.5 vs 1,708.5 chars (−1.2%) |

Controls reproduced the published evaluation before new numbers were trusted:
the v2 Sonnet candidate re-scored 80/96 cells (its published figure) and the
Gemini 3.8 candidate 96/96.

## What the gate changed: p1 → p2

`p1` passed stage 1 but failed stage 2 at 99.4% numbers kept: on
`2019_toward-net-zero-emissions-in-the-road-transport_1735--p16` it dropped the
chart's legend and axis-tick line (`图例：牵引车、载货车`,
`纵轴：0、20%、40%、60%、80%、100%；横轴：年份`) — visible text the base prompt
already asks for, displaced by the table-format rules.

`p2` adds one bullet to `FORMAT_RULES`: transcribe every chart's legend, axis
titles, axis tick values and axis labels as text, in reading order, even when the
chart is drawn as an image. Everything else is byte-identical. With `p2`:

- the page above keeps the axis line and the hard set reaches 99.8%;
- the figure-table defect that `p1` fixed stays fixed: 96/96 cells;
- the reference pages' transport divergence narrowed (p14 had 1,728 vs 557 chars
  under `p1`; under `p2` 1,883 vs 1,846).

## Residual notes

- The reference set's frozen text layer cannot score a raster map's labels; on
  `6722--p14` the two transports still differ in how much of the photographed
  map's street labels they transcribe. Neither arm's reference bars move.
- Numbers kept on the hard set equals the published best candidate (99.8%);
  Mistral OCR scores 83.9% there.
- Ordinary-page cost on the direct API ($18.99 per 1,000) is 2.5% above the
  OpenRouter rate measured in research §7.2 ($18.52); the Batch price is half
  the direct rate, which keeps the rebuild estimate near $300.
- `p2` is the version stamped on new rows (`<parse_model>+p2`). A version bump
  never re-parses stored text; re-parsing stays deliberate.
