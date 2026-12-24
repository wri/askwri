# =============================================================================
# QA Environment Configuration
# =============================================================================

project_name = "askwri-app"
environment  = "qa"
aws_region   = "us-east-2"

# VPC Configuration
vpc_cidr                 = "10.0.0.0/16"
availability_zones_count = 2

# Domain / SSL
domain_name            = "qa.askwri-app.org"
certificate_arn        = "arn:aws:acm:us-east-2:905418285725:certificate/2519ada5-98d9-43f5-9b31-e70801862222"
listener_rule_priority = 200

# ECS Configuration
container_port   = 3000
container_cpu    = 256   # 0.25 vCPU
container_memory = 512   # 512 MB
desired_count    = 1     # Lower for QA
min_capacity     = 1
max_capacity     = 1

# Health Check
health_check_path = "/api/health"

# Application Environment Variables
app_environment_variables = {
  "LOG_LEVEL" = "debug"
  "DB_HOST" = "askwri-db1.cty8g4ssygz9.us-east-2.rds.amazonaws.com"
  "DB_PORT" = "5432"
  "DB_NAME" = "qa"

  # Gates the per-request `model` override on batch-why, batch-relates,
  # alignment and translate — the knob `npm run eval:routes` sweeps with.
  # production.tfvars must never set it: it bounds accidents only, and anyone
  # who can read this task definition already holds the OpenAI key in it.
  # THE VALUE IS IN GIT, SO TREAT IT AS PUBLIC. It stops a stray caller and
  # nothing else; rotate it if a private value is ever wanted.
  "EVAL_MODEL_OVERRIDE_TOKEN" = "qa-route-sweep"
}

# =============================================================================
# Search Service Configuration (QA)
# =============================================================================

search_service_container_port   = 8000
search_service_container_cpu    = 1024  # 1 vCPU
search_service_container_memory = 8192  # 8 GB
search_service_desired_count    = 1
search_service_min_capacity     = 1
search_service_max_capacity     = 1
search_service_health_check_path = "/health"

# Search Service Environment Variables
search_service_environment_variables = {
  "LOG_LEVEL"   = "debug"
  "DEBUG"       = "true"
  "WORKERS"     = "1"

  # Query-expansion lanes + retrieval tunings (issue #353, merged in #357).
  # Turn the lanes ON in qa and apply the eval-gated knobs:
  #   - QUERY_UNDERSTANDING_ENABLED / QUERY_EXPANSION_LANES_ENABLED: the P1/P2
  #     flags gating the expansion lanes (topic_dense, geo_dense). OFF by
  #     default in code; ON here so the lane work ships in qa.
  #   - QUERY_UNDERSTANDING_LLM_ENABLED: P3 LLM sidecar (issue #362). Augments
  #     the deterministic tier with query variants, LLM-grade facets (suggest
  #     only in slice 1), intent, disambiguation. Dark by default; ON in qa for
  #     the gate. Deterministic-first; failure-soft; one cached call per query.
  #   - DEEP_RESCUE_MAX=10: 2nd-rerank up to 10 docs surfaced by a non-dense
  #     lane that sit deep in fused order and miss the cap-2 window when
  #     the lanes add diversity (d11/q11).
  # Eval-gated live 2026-08-22: cite_02 MAP 74.1->76.3, aR 87.5->89.6;
  # cite_01 MAP 37.6->37.1, aR 71.1->77.9; d3 AP 25->100. q1/q3/q8/q11
  # remain below flag-off (irreducible single-knob tradeoffs, see #357).
  # QA ONLY. production.tfvars is unchanged. Revert = remove these vars +
  # redeploy.
  "QUERY_UNDERSTANDING_ENABLED"      = "true"
  # 2026-11-27: the A1 arm (lanes + sidecar off) was measured per the
  # pre-registered experiment in docs/research/2026-11-27-lane-ablation.md and
  # FAILED the decision rule: cite_01 MAP 38.0 -> 40.8, but cite_02 77.2 ->
  # 74.7 (-2.5 pp against a 1.0 pp tolerance) and the off-topic flag went from
  # 2/3 to 0/3 on cite_02's negatives. Restored to the all-on config.
  # 2026-11-27: A2 (lanes OFF, sidecar ON) repeated A1's MAP exactly on every
  # positive case — cite_01 40.8/68.7, cite_02 74.7/86.9 — and failed the
  # pre-registered rule (cite_02 < 76.2). The sidecar restored abstentions only
  # (2/3) at a latency cost. The trade is lanes vs DOMAIN_EXPANSIONS; restored.
  "QUERY_EXPANSION_LANES_ENABLED"   = "true"
  "QUERY_UNDERSTANDING_LLM_ENABLED" = "true"
  # EXPANSION_FACETS: which tag facets get a semantic retrieval lane. Code
  # default is topic-only (P2.5 byte-identical). Adding geography enables the
  # geo_dense lane (issue #325 / geo-facet-wiring, embeddings backfilled to qa
  # 2026-08-20 via #351). JSON-array form because pydantic-settings parses
  # list[str] from env as JSON. QA ONLY; production.tfvars unchanged. Revert =
  # remove the var + redeploy.
  "EXPANSION_FACETS"                = "[\"topic\",\"geography\"]"
  # EXPANSION_LANE_WEIGHT removed 5a: it was a dead knob (not read by code).
  # Now wired as per-mode: cite_expansion_lane_weight / answer_expansion_lane_weight
  # in search-service/app/config.py (which records the sweep that chose them).
  # The EXPANSION_LANE_WEIGHT env var remains as an override for both if set.
  "DEEP_RESCUE_MAX"                 = "10"
}

# Ingestion Worker Environment Variables
#
# The worker's model comes from search-service/app/config.py (`worker_llm_model`)
# — there is no WORKER_LLM_MODEL env var to pin here. The old pin named a GPT-5.6
# id; one model source per the registry rule, the Python settings module.
#
# desired_count = 0: qa is a MIRROR, not an ingestion target. Both workers read
# the shared askwri-data bucket, but each only lists its own intake_s3_prefix,
# so a PDF dropped in intake/ reaches production alone and one dropped in
# qa-intake/ reaches qa alone. With both workers running the two databases
# diverged in both directions (2026-11-26: 326 documents only on production,
# 69 only on qa, and 52 document_relations on production with no qa
# counterpart). Staff curate in BOTH environments — Despina on production, Tori
# on qa — so neither side was a superset and no one-way copy was ever safe.
#
# Off by default, and the variable is authoritative (ecs.tf's ingestion_worker
# no longer ignores desired_count). To exercise the ingestion pipeline against
# qa deliberately, scale it up for the run and scale it back:
#   aws ecs update-service --cluster askwri-app-qa-cluster \
#     --service askwri-app-qa-ingestion-worker --desired-count 1 --region us-east-2
# Then pull the resulting documents into production rather than leaving them
# stranded in qa — see docs/runbooks/ (qa-ingestion-drift).
ingestion_worker_desired_count = 0

# SPARSE_EN_HANDLES must match the sparse-backfill operator's setting
# (docs/runbooks/qa-push-deploy.md Step 3) — qa's corpus was rebuilt flag-on
# 2026-07-26; without this, the worker's next re-ingest of a non-EN document
# would strip that document's English handles.
ingestion_worker_environment_variables = {
  "SPARSE_EN_HANDLES" = "true"
  # Nightly batch parse, matching production.tfvars. QA's worker is scaled to 0
  # (ingestion_worker_desired_count above), so these are inert until it is
  # scaled up for a run. Transport must stay inline (a presigned URL dies before
  # the batch runs) — see docs/research/2026-12-10-parse-batch-probe.md.
  # Kill switch: set PARSE_BATCH_ENABLED back to "false".
  "PARSE_BATCH_ENABLED"        = "true"
  "PARSE_BATCH_FILE_TRANSPORT" = "inline"
  # OpenRouter's 402 gate compares its own worst-case estimate (~$0.17/page,
  # assuming every page emits the full 24k-token budget) against the account
  # balance, not the actual spend (~$0.01-0.02/page). 500 pages/night keeps the
  # estimate near $86, inside a ~$129 balance; the rest waits for the next night
  # (held_by_cap). Raise only alongside the balance.
  "PARSE_BATCH_MAX_PAGES"      = "500"
  # Parse-batch failure notifications (worker/parsing/notify.py). Empty disables.
  "SNS_ADMIN_TOPIC_ARN"        = "arn:aws:sns:us-east-2:905418285725:ASKWRI_Admins"
}

# =============================================================================
# S3 Documents Configuration (QA)
# =============================================================================
# Uncomment and set these to enable S3 document downloads
# RDS Configuration
rds_security_group_id = "sg-0575d778d3c2efb0c"

documents_s3_bucket = "askwri-data"
documents_s3_prefix = "documents/"
cache_s3_prefix     = "cache/"
# Intake is per environment: the bucket is shared with production, and whichever
# worker lists a prefix takes the files under it. Must not start with, or be
# the start of, any other environment's intake_s3_prefix.
intake_s3_prefix = "qa-intake/"
