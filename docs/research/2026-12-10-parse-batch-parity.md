# Batch vs real-time parity gate — 2026-12-10

Gate for the nightly batch (spec §9.3), run on the frozen reference 8
(`evaluation/results/parser-comparison-2026-11-26-v2refs`), policy `p4`,
fingerprint from `policy.fingerprint()`.

- Real time: `run_adapter.py <set> --transport openrouter --concurrency 1` →
  `adapter/sonnet-p4-openrouter`, **$0.12**.
- Batch: `run_adapter.py <set> --transport openrouter-batch`
  (one OpenRouter batch, the worker's own `policy.batch_message_params`,
  transport `inline`) → `adapter/sonnet-p4-openrouter-batch`,
  batch-level billing **$0.0578** — 48% of the real-time cost for the same 8 pages.

## Result: PASS

| Measure | Bar | Real time | Batch | Verdict |
|---|---|---|---|---|
| Rows / errors | 0 errors | 8 ok, 0 errors | 8 ok, 0 errors | pass |
| Numbers kept (`num_recall`) | within 0.5 pt | 1.000 | 1.000 | pass |
| Text recall | — | 0.986 | 0.992 | pass (batch higher) |
| Rows behind best | 0 | 0 | 0 | pass |
| Median output chars | within 15% | 1,572 | 1,573 | pass (+0.06%) |
| Median output tokens (effort kept) | within 15% | 1,048 | 1,048 | pass (identical) |
| Outputs with HTML tables | 0 | 0 | 0 | pass |

Per page, `output_tokens` / chars (real time → batch):

| Page | tokens | chars |
|---|---|---|
| `8659--p1` | 1,048 → 1,048 | 3,084 → 3,084 |
| `8659--p4` | 1,377 → 1,146 | 3,379 → 3,043 |
| `1319--p8` | 1,560 → 1,561 | 1,572 → 1,573 |
| `1319--p12` | 734 → 734 | 747 → 747 |
| `6722--p10` | 334 → 319 | 619 → 591 |
| `6722--p14` | 286 → 286 | 551 → 551 |
| `9049--p7` | 1,414 → 1,389 | 2,870 → 2,846 |
| `9049--p13` | 628 → 627 | 1,399 → 1,396 |

Five of eight pages are near-identical; three are slightly shorter in the batch
(−1.8% to −16.8% tokens), all with equal or better numbers kept. The medians the
gate is written on are unchanged, so **effort is honoured in the batch** (a dropped
`output_config.effort` would have moved the median well below 15%).

## Not run here
`score_v2_method.py` against the `recovery-v2` set: that set is not present in this
worktree (`evaluation/results/` is not committed); the parity row above is the
gate's own bar and it passes on the reference 8 alone.

## Keys
The WRI worker key cannot submit a batch at all (403, account guardrail — see
`2026-12-10-parse-batch-probe.md`). This gate ran on a temporary key with batch
access; its results are a property of the API and the policy, not of the account.
