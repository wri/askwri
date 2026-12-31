from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Per-row document_chunks.embedding_model values and their vector dimensions.
# Both models keep scoped HNSW indexes during the cutover window (spec v3 §8.1).
EMBEDDING_DIMENSIONS = {
    "cohere-embed-v4": 1536,
    "text-embedding-3-small": 1536,
}


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""
    
    model_config = SettingsConfigDict(env_file=(".env", ".env.local"), env_file_encoding="utf-8", extra="ignore")

    # Application
    environment: str = "development"
    debug: bool = False
    port: int = 8000
    workers: int = 1
    log_level: str = "info"
    
    # Next.js Backend URL for communication
    nextjs_backend_url: str = "http://localhost:3000"

    # SecretStr so the value never renders in repr()/str(). BaseSettings has no
    # custom __repr__, so any exception embedding the settings object prints
    # every field — on 2026-07-23 a monkeypatch AttributeError in a routine
    # pytest run printed this key and the Mistral one in plaintext.
    # Consumers read os.getenv("OPENAI_API_KEY") directly, so nothing unwraps
    # this field today; it is declared for validation and must stay masked.
    OPENAI_API_KEY: SecretStr = SecretStr("")

    # Document storage paths (override for local dev, e.g. DOCUMENTS_LOCAL_DIR=./data)
    documents_local_dir: str = "/tmp/askWRI_docs"
    cache_dir: str = "/tmp/askWRI_cache"

    # Postgres-backed retrieval (Phase 0 cutover)
    database_url: str = ""          # postgresql://user:pass@host:5432/db (append ?sslmode=require for RDS)
    retrieval_backend: str = "legacy"  # "legacy" (CSV + boot-time build) | "postgres"

    # Keyword lane residency (postgres retrieval backend only):
    # "sparse" = Postgres-resident BM25 impact vectors in document_chunks.sparse,
    #            filtered per-query (status='searchable'); requires
    #            scripts/build_sparse_keyword.py to have run at least once.
    #            Rollback: set KEYWORD_BACKEND=memory to revert to legacy path.
    # "memory" = in-memory bm25s built at boot//reindex (legacy behavior, kept intact)
    keyword_backend: str = "sparse"  # "sparse" (default) | "memory"

    # English handles into SPARSE weights only (spec 2026-07-26 §3): when
    # true, build_sparse_keyword.py and the worker embed stage append
    # title_en (+ the curated English long summary, summary chunk only) to
    # the text that feeds sparse tokenization for language != 'en' docs.
    # Dense embeddings, chunk text and /query are untouched. Default OFF:
    # flag-off rebuild restores byte-identical current weights (rollback).
    sparse_en_handles: bool = False

    # Translation-pair suggestion thresholds (issue #325). Title is the primary
    # trigger; embedding is a high-bar secondary for retitled near-duplicates.
    # Measured on qa 2026-08-13: known pairs' embedding cosines span 0.63-0.76
    # while revised editions/country series reach 0.85-0.95.
    relation_title_threshold: float = 0.75
    relation_embed_threshold: float = 0.85

    # Query-time translation-pair filtering (issue #325). OFF by default:
    # activation is eval-gated (#333) — run cite+answer evals flag-off then
    # flag-on on the same harness before enabling in any environment.
    # Rollback is flag off; no reindex either way.
    translation_pairs_enabled: bool = False

    # Query-side translation for the SPARSE lane only (cross-lingual, 2026-07-24).
    # The BM25 lane is English-only by construction, so an English query cannot
    # match a Spanish body — not because the stemmer cannot handle Spanish, but
    # because nothing ever hands it Spanish. Translating the query moved bm25
    # rank 93->1 / 61->2 / 43->1 and recovered 3 outright misses on a 10-pair
    # probe. Dense (cohere-embed-v4) is already multilingual and is NOT affected.
    # Ships dark: disabled -> build_sparse_query is byte-identical to
    # expand_query_conservative.
    # DO NOT ENABLE AS-IS: sparse-only routing did not fix the cost — P7 left
    # the −42% result-list shrinkage unchanged and the flag-on cite eval (P8)
    # regressed recall 83.3 → 76.5, because RRF scores by rank and translated
    # terms push English chunks down the one sparse ranking (findings
    # 2026-07-24 §4). Enabling requires a separate translated RRF lane (the
    # recorded design direction), not this toggle. Also: zh translation is
    # useless to the sparse lane (CJK tokenizes as whole clauses).
    query_translation_enabled: bool = False
    query_translation_languages: str = "es,pt,zh"   # corpus languages, comma-separated
    # Measured 2026-11-27 (real _ANSWER_SYSTEM, es/pt/zh): gpt-5-mini spent
    # 1664-1792 reasoning tokens and took 18.9s median, so every first-hit
    # translation timed out at 3.0s; gpt-6-luna at reasoning_effort='none'
    # took 1.98s median with zero reasoning tokens. The effort field is set at
    # the call site (query_translate.py) — without it luna reasons by default.
    # Priced in app/usage_meter.py — update its table when changing this.
    query_translation_model: str = "gpt-6-luna"
    query_translation_timeout_s: float = 3.0

    # Query understanding (design 2026-08-19). Dark by default: flag-off is
    # byte-identical to the pre-feature pipeline (guarded by
    # tests/test_understanding.py + the P1 gate's flag-off eval run).
    # P1 ships the deterministic tier only (facet parsers, trigram
    # did-you-mean, tag-embedding topic sensing). Cost of enabling (P1): two
    # small SQL lookups + one cached embed reuse per query; no LLM call.
    query_understanding_enabled: bool = False
    # Initial conservative thresholds — MUST be re-derived from the labeled
    # fixture sets (tests/fixtures/didyoumean_queries.json,
    # facet_queries.json) before any flag-on deploy; never hand-tuned.
    spell_suggest_similarity: float = 0.45
    # df floor for correction targets: a suggested term must appear at least
    # this many times across titles/tags/aliases. Blocks 'corrections' of
    # ordinary English words to one-off title terms. Cost of raising it:
    # misspellings of rare-but-real corpus terms stop getting suggestions.
    spell_suggest_min_df: int = 2
    topic_sense_top_k: int = 3
    # 0.30 is a QUERY→tag floor, derived 2026-11-26 over qa's 756 topic tags
    # with the lane's own search_query embed call: 22 of 24 off-topic /
    # corpus-scoped-no-topic sentences clear ZERO tags, while 32 of 43 on-topic
    # eval queries clear it (top-1 median 0.352, 9 clear zero). Do NOT re-derive
    # this from tag→tag cosine: tag labels sit at mean 0.414 to each other
    # against a ~0.12 query→tag ambient, which makes 0.30 look like dead code
    # (#513). Lowering it admits off-topic ("weather" 0.294); raising it drops
    # legitimate on-topic queries.
    topic_sense_min_cosine: float = 0.30
    # P2/P2.5 multi-lane fusion (design 2026-08-19 §4.3). Dark by default;
    # active only when query_understanding_enabled is ALSO on (lanes_active()).
    # Cost of enabling: one tag_aliases SELECT per query (diagnostic) plus,
    # when topic_sense matches tags, one TopicTagRetriever DB query (docs-by-tag)
    # and 2x weight on the original lanes. Flag-on ALSO retires
    # DOMAIN_EXPANSIONS OR-stuffing on the original sparse lane (the gated
    # retirement, spec §4.3). Flag-off is byte-identical, OR-stuffing included.
    query_expansion_lanes_enabled: bool = False
    # Which facets get a semantic retrieval lane (one lane per matching facet).
    # Default topic-only = P2.5 byte-identical. Add 'geography' to enable the
    # geo lane (gated, P2.6). No per-facet flag; the master flag above gates all.
    expansion_facets: list[str] = ["topic"]
    # Alias-expansion caps — mirror expand_query_conservative's shape
    # (3 groups x 2 terms) so what replaces it is auditable against it.
    alias_expand_max_groups: int = 3
    alias_expand_max_terms: int = 2

    # P3 LLM understanding sidecar (design 2026-08-19 §4.1, §7). Dark by
    # default; active only when query_understanding_enabled is ALSO on.
    # One strict json_schema OpenAI call per query, lru_cached, short
    # timeout, one attempt (no retry loop in the request path, design §5).
    # Model is a small fast current-gen model via the existing OpenAI path
    # (design decision #5 — NOT Bedrock/Haiku). gpt-6-luna is the volume tier
    # of the GPT-6 class. Measured 2026-11-27 on this prompt: luna at
    # reasoning_effort='none' medians 0.91-1.09s against gpt-5.4-mini's 1.27s,
    # no reasoning tokens (one 6.9s tail sample in 6, which the 4.0s timeout
    # degrades softly). Without the effort field luna reasons by default and
    # takes 5.0-6.4s, and temperature=0 is rejected outright.
    # LLM facets are suggest-only (slice 1) so facet noise is invisible;
    # variants (the retrieval win) are clean. Swap is an env/code change, not
    # a contract change. Flag-off is byte-identical to the deterministic tier.
    query_understanding_llm_enabled: bool = False
    # Priced in app/usage_meter.py — update its table when changing this.
    query_understanding_llm_model: str = "gpt-6-luna"
    query_understanding_llm_timeout_s: float = 4.0

    # Slice 5a (design §4.3 + user direction 2026-08-25): per-mode
    # expansion-lane RRF weight. Values DERIVED from a live-qa sweep
    # (eval-minimal EVAL_EXPANSION_LANE_WEIGHT, 2026-08-26), not guessed:
    #   cite 0.5: best on cite_02 (MAP 80.1 / aR 88.8 vs 72.4 / 86.7 at 1.0) —
    #     the 2x original multiplier + 0.5 expansion is the sweet spot; 1.0
    #     dilutes direct-match goldens (d3 20->100 at 0.5). Regresses cite_01
    #     q8 (67->47) — an irreducible cite_01/cite_02 tradeoff (slice 5b:
    #     per-query intent adaptation, not a single mode default).
    #   answer 1.0: best on answer_02 (MAP 80.2 / aR 87.5); 0.25 HURTS
    #     (73.9 / 81.3). Answer retrieves the specific source doc — expansion
    #     lanes help find it, so high weight helps. Precision-first here means
    #     "find the one right doc", not "narrow the pool".
    # The 2x original multiplier stays (the recall-vs-precision asymmetry).
    # EXPANSION_LANE_WEIGHT env overrides both (back-compat with qa.tfvars).
    # Re-gate at production corpus scale before any production flag-on.
    cite_expansion_lane_weight: float = 0.5
    answer_expansion_lane_weight: float = 1.0

    # #522: how a positive constraint facet applies — "filter" (drop the
    # mismatches; every environment's behaviour) or "boost" (keep everything,
    # add one RRF vote at rank 1 — `facet_boost_weight / (60 + 1)` — to the
    # verified matches). Boost exists to measure shaping vs filtering; a value
    # that is neither fails at startup rather than running the filter arm and
    # being recorded as the boost arm.
    facet_mode: Literal["filter", "boost"] = "filter"
    facet_boost_weight: float = 1.0

    # Phase 1 ingestion worker
    worker_poll_seconds: int = 10
    worker_max_attempts: int = 3
    worker_reap_minutes: int = 15              # requeue 'running' jobs idle longer than this
    # GPT-6 volume tier, at reasoning_effort='none' (worker/llm.py): summaries
    # and tagging are batch work where reasoning tokens buy nothing.
    worker_llm_model: str = "gpt-6-luna"
    intake_s3_prefix: str = "intake/"          # watched S3 prefix (bulk drop)
    intake_local_dir: str = ""                 # local-dev alternative to S3 intake
    documents_s3_bucket: str = ""              # reuse the existing env var name
    documents_s3_prefix: str = "documents/"
    tag_confidence_accept: float = 0.7         # >= -> accepted, else suggested
    tag_candidate_top_n: int = 20              # retrieve-then-classify candidate set size
    tag_reclassify_concurrency: int = 4        # reclassify_jobs claim parallelism
    tag_embed_batch_size: int = 100            # one-time/batch tag-embedding build
    classify_topic_only: bool = False          # restrict a classify run to the topic facet
    reclassify_poll_first: bool = True          # poll reclassify_jobs before ingestion_jobs
    quality_min_chars_per_page: int = 200      # extraction_confidence gate input
    # SNS topic for admin notifications (parse-batch failures). Empty disables
    # notifications (local dev, tests). Set to the ASKWRI_Admins topic ARN in
    # deployed environments.
    sns_admin_topic_arn: str = ""

    # Metadata judge (docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md).
    # A System One decision model through OpenRouter's Decisions API, on the
    # same WRI key as the parser (openrouter_api_key). Pinned, never an alias:
    # judge_threshold is calibrated against this exact model
    # (worker/judge_calibrate.py, evaluation/judge/).
    judge_model: str = "cloudflare/clef-flash"   # calibrated: evaluation/judge/calibration-2026-12-08.md
    judge_threshold: float = 0.7                 # calibrated: same report
    judge_autopromote: bool = True    # False: score and record, never promote
    judge_text_chars: int = 12000     # same window the extractor reads (parse.py)
    judge_timeout_s: float = 60.0

    # Dense embedding model for BOTH worker chunk writes and query-side
    # retrieval (spec v3 §4: Cohere embed-v4 via Bedrock — an API call, no
    # self-hosted model). The English bm25s sparse lane is independent of
    # this and unchanged. Rollback: EMBEDDING_MODEL=text-embedding-3-small
    # while the 3-small rows/index still exist.
    embedding_model: str = "cohere-embed-v4"

    # PDF parse backend. "pypdf" = the PDF's text layer (code default: needs
    # no key; stays the validation oracle). "sonnet" = Claude Sonnet 5.5
    # transcribing one page per request under worker/parsing/policy.py.
    # Selected per environment through the worker's env. Any other value fails
    # at startup: before 2026-12 an unknown value silently fell through to
    # pypdf. Existing rows stamped 'mistral' stay valid as data (see
    # worker/stages/parse.py REUSABLE_BACKENDS).
    parse_backend: Literal["pypdf", "sonnet"] = "pypdf"
    # The parser model's canonical (Anthropic API) id, stamped on new rows as
    # "<parse_model>+<POLICY_VERSION>". Changing it does NOT re-parse stored
    # text: re-parsing is deliberate (reingest_all --reparse, FORCE_REPARSE).
    parse_model: str = "claude-sonnet-5-5"
    # The same model's OpenRouter route. tests/test_model_pins.py asserts it
    # names parse_model; the worker refuses a response served by anything else.
    parse_openrouter_model: str = "anthropic/claude-sonnet-5.5"
    # SecretStr (see OPENAI_API_KEY above). Unwrap only in
    # worker/parsing/openrouter.py:_auth_header.
    openrouter_api_key: SecretStr = SecretStr("")
    # Pages in flight per document. Measured 7.2 s/page (research §7.2), so 8
    # keeps a 300-page document near 5 minutes, inside WORKER_REAP_MINUTES (15).
    parse_concurrency: int = 8
    parse_page_timeout_s: float = 300.0
    # Attempts per page before the document fails (retryable HTTP, truncation,
    # empty output on a page with text). A non-retryable error stops at once.
    parse_page_attempts: int = 3
    # pypdf's per-content-stream parsing budget (tokens: operands, operators,
    # array/dict elements). pypdf's own default is 2_000_000, which InDesign
    # exports blow past — they position every glyph, so one page's stream can
    # need several million (measured 4.8M on a 22 MB stream) and
    # the whole document failed with LimitReachedError. 20M covers the largest
    # stream pypdf will accept at all (maximum_declared_stream_length 75 MB at
    # the observed ~0.22 tokens/byte); the declared-length and decoding caps
    # still bound memory independently. Raise it for a corpus that still trips.
    parse_pypdf_stream_budget: int = 20_000_000
    # Worker-wide escape hatch: bypass the parse cache for every job. For one
    # document, use `reingest_all --ids <id> --reparse` instead.
    force_reparse: bool = False

    # Nightly batch parse (docs/superpowers/specs/2026-12-10-large-doc-nightly-batch-parse-design.md).
    # Off: every job parses in real time whatever its parse_mode (the kill
    # switch, and the default until rollout). Results of batches already
    # submitted are still collected while off.
    parse_batch_enabled: bool = False
    parse_batch_timezone: str = "America/New_York"
    parse_batch_submit_local: str = "00:00"   # HH:MM in parse_batch_timezone
    parse_batch_max_pages: int = 5000         # per night; the rest goes first the next night
    parse_batch_retry_days: int = 3           # 402-parked pages -> real time after this many days
    parse_batch_poll_minutes: int = 10        # how often submitted batches are checked
    parse_batch_stale_hours: int = 30         # submitted longer ago than this -> real time
    # A batch OpenRouter just accepted answers 503 "not readable yet" for a
    # short while. Within this window that is not an error: wait for the next
    # poll instead of recording a collection error and alerting.
    parse_batch_readable_grace_minutes: int = 5
    # Same model as parse_openrouter_model (tests/test_model_pins.py).
    parse_batch_route: str = "anthropic/claude-sonnet-5.5"
    # How a batch item reaches its page: "inline" (base64 in the item body) or
    # "url" (presigned S3 link). Probe 5.4.1: url items failed ("Unable to
    # download the file") because a link signed with the task role's temporary
    # credentials dies before the batch runs; inline succeeded. Inline needs
    # OpenRouter to permit it for the account.
    parse_batch_file_transport: Literal["url", "inline"] = "inline"
    parse_page_url_ttl_s: int = 172800        # presigned link lifetime (48h)
    # Single-page files (split once, reused by batch, recovery and resume).
    # Deleted once the document's text is stitched.
    parse_pages_s3_prefix: str = "derived/parse-pages/"
    # finish=length: one retry at policy.LENGTH_RETRY_MAX_TOKENS before the
    # text-layer fallback. Probe 5.4.3: false when the overflow is repetition,
    # not reasoning.
    parse_length_retry: bool = True
    # Flag-only quality check (spec 4.3): pages under this numbers-kept ratio
    # are flagged low_quality. Never retries or fails anything.
    parse_quality_flag_below: float = 0.85

    # Bedrock placement for embed-v4 (spec v3 §5): infra is us-east-2 but
    # embed-v4 is not natively there — call the nearest hosting region
    # (cross-region, still in-AWS/IAM).
    bedrock_embed_region: str = "us-east-1"
    # Priced in app/usage_meter.py — update its table when changing this.
    bedrock_embed_model_id: str = "cohere.embed-v4:0"
    # Per-call text batch for bulk document embeds (Cohere API cap 96 is the
    # ceiling). Large docs at 96 blow the tokens/min bucket and error whole
    # worker jobs — bulk re-ingests/re-embeds set 24 (with
    # AWS_RETRY_MODE=adaptive).
    bedrock_embed_batch_size: int = 96
    # Tokens/min budget the bulk embed path paces itself against. On-demand
    # embed-v4 is 150k TPM; the cross-region inference profile
    # (us.cohere.embed-v4:0) is 300k. A single large document can exceed the
    # on-demand bucket on its own (sample hindi document: 560 chunks = 252,058
    # billed tokens), so embed_documents paces batches instead of relying on
    # retries — retries only help when the burst fits the bucket. 0 disables
    # pacing.
    bedrock_embed_tpm: int = 150000

    # Bedrock placement for Cohere Rerank 3.5 (spec v3 §5): not hosted in
    # us-east-2 — call the nearest hosting region.
    bedrock_rerank_region: str = "us-east-1"
    # Priced in app/usage_meter.py — update its table when changing this.
    bedrock_rerank_model_id: str = "cohere.rerank-v3-5:0"

    # Candidate-set size sent to the Rerank API. Cost/latency scale with doc
    # count (spec §9: rerank dominates the per-query budget) — the fused RRF
    # list is cut to this many before the call.
    rerank_candidates: int = 100

    # Cite-mode candidate diversification: fused chunk lists cluster in a
    # handful of top docs (measured: 100 chunks from 5 docs on the golden
    # set), so cap each doc's chunks in the candidate set to spread the
    # slots across documents. Doc-level recall lever at unchanged API cost.
    # Answer mode is uncapped — it wants the best chunks wherever they live.
    cite_rerank_per_doc_cap: int = 2

    # Answer mode leaves this None by default (best chunks wherever they
    # live). Set > 0 to diversify the reranker candidate pool when embed-v4
    # concentrates a query's top chunks in one doc (ans_006: all 15 retrieved
    # chunks came from a single doc after the cutover). Value tuned via the
    # answer per-doc-cap A/B; None preserves the pre-existing behaviour.
    answer_rerank_per_doc_cap: int | None = None

    # Answer-mode query translation (design 2026-09-09,
    # docs/plans/2026-09-09-answer-mode-query-translation-design.md): translate
    # the question into the selection's non-English languages, seed the rerank
    # candidates from a dense retrieval per translation, and rerank once per
    # query with a max-merge. Flag-dark: off => byte-identical behavior.
    answer_translation_enabled: bool = False
    answer_translation_max_langs: int = 2
    # The seed is recall, not precision — Cohere filters it. Corpus-wide dense
    # under a translated query puts the evalset's zh evidence at ranks 59-189
    # (measured 2026-09-09); doc-scoping trims a little more. 200 within the
    # selection carries it. Cost note: candidates 100 + 200×langs, each rerank
    # call bills per 100 docs — see the design doc's cost section.
    answer_translation_seed_k: int = 200
    # The sparse lane's 3s query_translation_timeout_s is tuned for cite-mode
    # latency ("a slow translator must not hold a search hostage"); observed
    # 2026-09-09, a gpt-5-mini zh translation of an answer question exceeds
    # it (~3.2s+). Answer mode runs multi-second end to end (dense + rerank +
    # synthesis), so it can afford its own budget.
    answer_translation_timeout_s: float = 8.0

    # Cite mode thresholds on Cohere Rerank's 0-1 relevance-score scale
    # (spec v3 §0.1: re-derived, NOT the old ms-marco raw logits — those
    # values, e.g. floor -9.0, would pass everything on this scale).
    # Derived 2026-07-22 from live-Bedrock score capture (11 golden cite
    # queries + 16-query non-EN smoke set, per-doc-capped candidates) and
    # re-derived after EACH corpus change — the floor moves every time the
    # chunk text or embedding model changes (0.08 on the 3-small corpus →
    # 0.10 post-embed-cutover → 0.09 post-Mistral-re-parse, which holds the
    # recall gate at R83.1 with P30.6/F1 44.7).
    #
    # Re-derived 2026-12-03 on the Sonnet-parsed qa corpus (the corpus
    # production also serves) at the product's own config, on the flags-off arm
    # ONLY — the deterministic arm production runs and the one the QA gate
    # measures. The pre-registered rule KEPT 0.09 (no junk band is left to sit
    # on: lowest bands 14.0%/18.2%, precision flat 14-18% up to 0.20, and every
    # floor below 0.07 loses >2pt golden macro precision).
    #
    # 2026-12-03: 0.05 was tried and reverted the same day. On the flags-off
    # arm it looked like a recall purchase (cite_01 43.1/69.9 -> 44.8/79.0,
    # cite_02 unchanged, at the cost of -4.9pt golden EN macro precision). On
    # the expansion-on arm QA actually serves it cost more than it bought:
    # cite_02 MAP 73.7 -> 72.3 and recall 88.2 -> 85.7, while cite_01 gained
    # only +0.2 MAP / +4.0 recall. At 0.05 the extra weak documents displace
    # relevant ones inside the maxResults=25 window — AP is not monotone in the
    # floor, so a flags-off sweep cannot predict that. Reverted to 0.09 by the
    # owner; 0.05 stays the recorded candidate for the precision/recall
    # follow-up (the [0.05,0.09) band is 8.1% precise on cite_01, 0% on
    # cite_02), which needs the expansion-on arm measured, not inferred.
    # On the flags-off arm the floor accounts for at most 0.6pt of cite_02's
    # -2.7pt; the -2.7 itself was measured on QA's expansion-on arm (see
    # docs/research/2026-12-03-cite-floor-rederivation-sonnet.md, which carries
    # both arms and the trail for the follow-up).
    # Re-derive with scripts/capture_cite_scores.py (--evalset for the gen-2
    # sets) + analyze_cite_scores.py after any candidate-pool change; the
    # deployed cutover gets its own derivation.
    # TODO(golden-set): formal per-language floor/tier recalibration.
    cite_logit_floor: float = 0.09        # Drop docs below this relevance score
    cite_strong_threshold: float = 0.70
    cite_partial_threshold: float = 0.30

    # Cite mode: show a real passage for documents whose best-scoring chunk is
    # the synthetic summary node (title+summary), keeping the summary node's
    # score and tier so ranking is unchanged by construction. Answer mode has
    # stripped summary nodes since #140; cite mode never did (issue #233).
    #
    # Cost of enabling, measured 2026-07-27 on 50 cite queries (11 golden + 39
    # cross-lingual) against the real pipeline — see the issue for the harness:
    #  - document set, order, score, tier: IDENTICAL (the score is carried over)
    #  - changes ONLY `content`, `page` and `metadata.chunk_id` for the affected
    #    docs: 19/746 rows on live qa (1.0% of the golden set, 3.1% of the
    #    cross-lingual set, where it is rank 1 in 10 of 39 queries)
    #  - 15/16 affected docs had a real chunk in the reranked set to substitute;
    #    the remainder keep today's behaviour (summary text) rather than vanish
    # Default off so the merge is behaviour-neutral; activate via env/tfvars.
    cite_substitute_summary_passage: bool = False

    # CloudWatch EMF latency metrics: one pure-JSON stdout line per /query
    # with per-stage timings (L0 latency instrumentation). The ECS awslogs
    # driver ships it; CloudWatch parses the embedded metric format.
    emit_emf_metrics: bool = True

    # SSL/Zscaler VPN Workaround
    use_custom_ssl_client: bool = False
    custom_ca_bundle: str = ""

    @property
    def embedding_dimension(self) -> int:
        return EMBEDDING_DIMENSIONS[self.embedding_model]

@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
