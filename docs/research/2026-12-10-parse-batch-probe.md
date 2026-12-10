# Probe: OpenRouter batch, the page ladder's edges (2026-12-10)

Operator probe for the large-document / nightly-batch plan
(`docs/superpowers/plans/2026-12-10-large-doc-nightly-batch-parse.md`, Task B2).
Cost $0.83 total (5 sync calls on the WRI key) plus $0.0023 (one batch on a key
without the guardrail). No database writes.

## Headlines

1. **The WRI key's account cannot submit batches at all.**
   `POST /api/v1/batches` returns 403: "Batch is not available under a guardrail
   with Sensitive Info, prompt-injection, or Armor rules, because Batch cannot
   apply them." Chat completions on the same key work, and the identical submit
   succeeds on a key without that guardrail. Until the guardrail is lifted on the
   WRI OpenRouter account, the nightly batch has no production use.
2. **Transport is `inline` (base64), not `url`.** On the unguarded key, the
   presigned-URL item failed with `invalid_request_error`, "Unable to download the
   file. Please verify the URL and try again." (not billed); the inline base64 item
   returned 200 and transcribed the page. A URL signed with the task role's
   temporary credentials does not survive to when the batch runs.
3. **`finish=length` is reasoning-token consumption.** Retrying with a bigger
   budget is the fix; `PARSE_LENGTH_RETRY` stays on.
4. **The image path works at the current 2000 px long edge**, and the oversized-page
   population is 28 pages across 4 documents, not 4.

## Batch API shape (measured)

Batch `batch-1796911673-Vuaeo2lT5lDZJM5qiMm7`, 2 items, `completed 1 / failed 1`.

| Measure | Result |
|---|---|
| Batch usage | `prompt_tokens 1941`, `completion_tokens 71`, `cost $0.002296` |
| Same page, synchronous | $0.0046 — the batch discount is exactly 50% |
| Result envelope | `{data, has_more, next_cursor, object}` |
| Item | `{custom_id, error, id, response}`; failed item: `error{type,message,param}` + `response.status_code: null` |
| Item body | Anthropic Messages shape (`content`, `stop_reason`, `usage`, `provider`) |
| `model` | batch object: `anthropic/claude-sonnet-5.5-20260928`; item body: undated `anthropic/claude-sonnet-5.5` — both forms must be accepted |
| Per-item `usage` | `input_tokens`, `output_tokens`, `output_tokens_details.thinking_tokens`, `cache_*`, `service_tier: "batch"`, **`cost: null`** — per-page cost must be apportioned from the batch-level `usage.cost` |
| `stop_reason` | `end_turn` (the batch body does not use `max_tokens`) |

## Results pagination: the parameter is `cursor`

Measured with free GETs against the finished batch:

| Request | Result |
|---|---|
| `GET …/results` | 200, all items, `has_more: false`, `next_cursor: null` |
| `GET …/results?limit=1` | 200, one item, `has_more: true`, `next_cursor: "<opaque>"` |
| `GET …/results?limit=1&after=<cursor>` | **400** `Invalid batch results query.` |
| `GET …/results?limit=1&cursor=<cursor>` | **200**, the next item |
| `next_cursor`, `page_token`, `starting_after` as the parameter | **400** each |

So the collector must send `cursor=`. The implementation plan had written `after=`;
that name is rejected by the API.

## `length` overflow: reasoning tokens (173A p263, 3,871-char text layer)

| Run | finish | completion | reasoning | text chars | repetition | cost |
|---|---|---|---|---|---|---|
| 24k budget | `max_tokens` | 24,000 | 24,000 | 0 | 0.0 | $0.2499 |
| 64k budget, 900 s | `end_turn` | 47,555 | 42,905 | 7,432 | 0.0 | $0.4854 |

The whole budget went to reasoning and none to text, with no repetition — the
"reasoning used the budget" case, not a degenerate loop. The 64k retry finished
the page cleanly. `PARSE_LENGTH_RETRY` stays `true`; no split step is warranted.
One such page costs $0.735 end to end at real-time prices, and 173A has 348 pages,
so a re-parse of that document is dominated by this class of page.

## Oversized pages: the image path at 2000 px

| Document | Page | Page PDF | JPEG at 2000 px | finish | completion | reasoning | text chars | cost |
|---|---|---|---|---|---|---|---|---|
| 141A TreeCoverChange (one-page document) | 1 | 35.8 MB | 1.06 MB | `end_turn` | 6,103 | 1,147 | 14,127 | $0.070 |
| 80A kampala | 1 | 26.9 MB | 696 kB | `end_turn` | 951 | 0 | 2,514 | $0.018 |

Both complete and readable. The encoded JPEG stays near 1 MB, far under the 5 MiB
item limit, so `IMAGE_MAX_BYTES` never binds at this edge; `IMAGE_LONG_PX` stays
2000.

Population (measured locally, free):

| Document | Pages | Pages > 22 MB |
|---|---|---|
| 141A TreeCoverChange | 1 | 1 |
| 173A worldresources1986 | 348 | 0 |
| 2017_en-performance | 22 | 0 |
| 2026_50-anos-ciclovia | 13 | 4 |
| 2026_fortaleciendo-sinergias | 22 | **22** (23–49 MB each) |
| 59A tackling-plastic-pollution | 83 | 0 |
| 80A kampala | 24 | 1 |

28 pages, not 4. `2026_fortaleciendo-sinergias` has every page oversized — most
likely one shared resource dictionary copied into each page. At $0.02–0.07 per
image page that document costs $0.4–1.5 to parse: acceptable, but it is the one to
watch.

## Not answered

The inline/`url` comparison and the envelope shape came from a key without the WRI
guardrail, so they describe the API, not the WRI account's permission. Temporary
credential lifetime under `url` transport was never observed, because in that
configuration the item fails at fetch rather than at signing.
