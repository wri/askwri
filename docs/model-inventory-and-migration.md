# AskWRI model configuration & inventory

**As of 2026-11-30.** Replaces the Aug-2026 migration plan: every id that plan named is retired,
and no model id may live outside the two files below.

## Mechanism: one registry per runtime

The app tier and the search service are different processes in different runtimes, so each has
exactly one place a model id is written down.

**App tier (Node) — `src/config/models.ts`**

| Export | Decides |
|---|---|
| `MODELS` | every id the code can be configured to run: tier, capability flags, $/1M |
| `ASSIGNMENT` | the six tasks → the model each runs. Nothing else decides this |
| `TASK_EFFORT`, `TASK_SERVICE_TIER`, `TASK_EVIDENCE` | the per-task knobs |
| `LEVERS` (`MODEL_<TASK>`) + `resolveModel()` | the validated override: a lever naming an unregistered id throws at process load |

`src/lib/request-profile.ts` turns (task, model, input) into wire params.
`src/__tests__/models-registry.test.ts` is the guard: assigned ids are known **and priced**, and
no source file reads an `OPENAI_MODEL*` variable.

**Search service + ingestion worker (Python) — `search-service/app/config.py`**

`query_understanding_llm_model`, `query_translation_model`, `worker_llm_model` — the same three
ids the worker and the request-path sidecars had hardcoded before.
`search-service/tests/test_model_pins.py` is the guard: every OpenAI pin is a GPT-6 class id, and
every `chat.completions.create` call declares its `reasoning_effort`.

**Rules that follow**

- A model id anywhere else is a bug: no `OPENAI_MODEL*` / `WORKER_LLM_MODEL` env vars, no
  terraform default, no eval script with its own copy.
- A reasoning model gets an explicit `reasoning_effort`. The GPT-6 class reasons by default when
  the field is absent — measured 2026-11-27 on the real prompts: 5.0–6.4 s vs 0.9–1.1 s on the
  understanding prompt, 18.9 s vs 1.98 s on the translate prompt, and a hard 400 wherever
  `temperature` is set.
- Retired ids stay in `MODELS` (known ≠ assigned) so a `MODEL_<TASK>` lever can back out to one.

## Current inventory

| Task | File | Model | Effort | Fast tier |
|---|---|---|---|---|
| answer synthesis | `src/config/models.ts` `ASSIGNMENT` | `gpt-6.1-terra` | low | yes |
| answer pre-filter (flag off) | same | `gpt-6-luna` | none | no |
| why / batch-why | same | `gpt-6-luna` | none | yes |
| relates / batch-relates | same | `gpt-6-luna` | none | no |
| alignment | same | `gpt-6.1-terra` | low | yes |
| translate (passage translation) | same | `gpt-6-luna` | none | no |
| query understanding sidecar | `search-service/app/config.py` | `gpt-6-luna` | none | no |
| query translation (disabled) | same | `gpt-6-luna` | none | no |
| worker: summaries, tagging, title_en, metadata | same | `gpt-6-luna` | none | no |
| worker: PDF parse | same | `claude-sonnet-5-5` (`parse_model`; OpenRouter route `parse_openrouter_model` = `anthropic/claude-sonnet-5.5`) | high | — |

Non-OpenAI, same config file: embeddings `cohere-embed-v4` (Bedrock `cohere.embed-v4:0`), rerank
`cohere.rerank-v3-5:0`, and the PDF parser above. The parser runs through OpenRouter under parse
policy `p1` (`search-service/worker/parsing/policy.py`), with the request pinned to Anthropic only
(`allow_fallbacks=false`, `data_collection=deny`); the worker logs OpenRouter's billed cost per
document — parse cost has never flowed through `search-service/app/usage_meter.py`.

**Terraform:** carries no model id. The worker's model reaches it only through
`search-service/app/config.py`; the old `worker_llm_model` variable and `WORKER_LLM_MODEL` env
injection were deleted (2026-11-30) so the settings module is the single source.

**Sweepable on QA:** batch-why, batch-relates, alignment and translate take a per-request `model`
override gated by `EVAL_MODEL_OVERRIDE_TOKEN` (`qa.tfvars`), so `npm run eval:routes` can compare
two registered models on one frozen retrieval.

## Validation status

- App tier: the `ASSIGNMENT` rows were measured against deployed QA on image `6ad67fc`
  (`docs/superpowers/handoffs/2026-11-18-qa-baseline-models.md`) and the 6-class flips carry
  evalset baselines (`evaluation/baselines/2026-11-18-*`).
- Python sidecars and worker: **not eval-gated**, but no longer unmeasured either.
  - The 2026-11-30 switch to `gpt-6-luna` was chosen on class tier, latency (above) and output
    shape (valid JSON on the same prompts).
  - Understanding sidecar: the pre-registered A2 arm re-run with luna reproduced the
    `gpt-5.4-mini` result exactly (40.8 / 68.7 and 74.7 / 86.9, 2/3 abstained, one false
    positive) — the sidecar model is not a retrieval factor with lanes off
    (`docs/research/2026-11-27-lane-ablation.md` Part 6).
  - Ingestion worker: 6-document spot-check through the deployed QA worker (2 en, 2 zh, 2 es),
    0 errors, `model_version = gpt-6-luna` on every row, 28 of 29 topic tags semantically
    unchanged, one document less specific. No eval; no production-document check.
  - Query translation is disabled everywhere, so its model has no live exposure.
