# Secret & env-var rotation runbook (ECS via GitHub secrets)

How deployed environment variables and API keys actually flow, why you cannot
durably change one in the AWS console, and the proven procedure for rotating one
without leaking it. Written 2026-07-23 from the qa Mistral-key rotation, which is
the worked example throughout.

---

## If a new key landed in the wrong place (read this first, 2026-12-02)

A key was installed on 2026-12-02 in two places that do **not** reach production, and one
deploy later qa's ingestion worker was built pointing at the **production** database. That is
the exact failure this section prevents.

**Resolved — verified 2026-12-03 against the live task definitions (database names only, no
values printed):**

| Service | qa | production |
|---|---|---|
| Web app (`DB_NAME`, no `DATABASE_URL`) | `qa` | `production` |
| Search service (`DATABASE_URL`) | `qa` | `production` |
| Ingestion worker (`DATABASE_URL`) | `qa` — task def :185, desired 0 by design (qa is a mirror) | `production` — task def :14, 1/1 running |
| Worker `PARSE_BACKEND` | `pypdf`, no `OPENROUTER_API_KEY` | `sonnet`, `OPENROUTER_API_KEY` present |

Secret write times at verification: repo-level `INGESTION_WORKER_ENV` 2026-12-02 21:29Z,
`production` environment `INGESTION_WORKER_ENV` 2026-12-03 06:40Z. qa still has no OpenRouter
key; that only matters if someone scales the qa worker up to test ingestion.

To re-run this check for any service, print only the database name:

```bash
aws ecs describe-task-definition --region us-east-2 --task-definition "$(aws ecs describe-services \
  --region us-east-2 --cluster askwri-app-<env>-cluster --services askwri-app-<env>-<service> \
  --query 'services[0].taskDefinition' --output text)" \
  --query "taskDefinition.containerDefinitions[].environment[] | [?name=='DATABASE_URL'].value | [0]" \
  --output text | sed -E 's#.*/([^/?]+).*#\1#'
# <service>: ingestion-worker | search-service ; the web app service is askwri-app-<env>-service
```

**The only places that matter:**

| Where the env var is used | Where to set it |
|---|---|
| production ingestion worker | GitHub → Settings → **Environments → `production`** → Environment secrets → `INGESTION_WORKER_ENV` |
| qa ingestion worker | GitHub → Settings → **Secrets and variables → Actions** (repo-level) → `INGESTION_WORKER_ENV` |

Two rules, both learned the hard way:

1. **A repo-level secret never reaches production.** The production deploy job runs inside the
   `production` environment, and an environment secret with the same name wins. Setting the
   repo-level one looks like success and changes only qa.
2. **Never put production's value in the repo-level secret.** qa reads the repo-level one, so
   a production `DATABASE_URL` there builds a qa worker that writes to the production
   database. Check the database name in the value before saving (`.../qa` vs `.../production`).

**The value must contain all 8 keys, not just the new one.** If the JSON is replaced with only
`OPENROUTER_API_KEY` + `PARSE_BACKEND`, the worker loses `DATABASE_URL`, `OPENAI_API_KEY` and
the Bedrock settings and stops working:

```
AWS_MAX_ATTEMPTS, AWS_RETRY_MODE, BEDROCK_EMBED_BATCH_SIZE, BEDROCK_EMBED_MODEL_ID,
DATABASE_URL, OPENAI_API_KEY, OPENROUTER_API_KEY, PARSE_BACKEND
```

Do not add `ENVIRONMENT`, `DOCUMENTS_S3_BUCKET`, `DOCUMENTS_S3_PREFIX`, `INTAKE_S3_PREFIX`,
`SEARCH_SERVICE_URL`, `PYTHONUNBUFFERED` or `SPARSE_EN_HANDLES` — Terraform already sets
them, and duplicating a name puts it twice in one container definition.

**Parameter Store is the team's master copy; GitHub is what reaches ECS.** The convention
(README, "Environment secrets") is to keep each JSON blob in SSM Parameter Store and copy it
into the GitHub secret of the same name. Nothing in Terraform or the workflows reads Parameter
Store, so updating it alone changes nothing — always update both. Because each secret name
exists twice in GitHub (repo-level = qa, `production` environment = production), Parameter
Store needs a separate entry per environment to mirror both.

**Moving non-secret keys out of the secret.** `PARSE_BACKEND`, `AWS_RETRY_MODE`,
`AWS_MAX_ATTEMPTS`, `BEDROCK_EMBED_MODEL_ID` and `BEDROCK_EMBED_BATCH_SIZE` are not secret and
could live in `ingestion_worker_environment_variables` in `terraform/environments/<env>.tfvars`
(committed to git, so public). If you move one, add it to tfvars and remove it from the secret
JSON in the same deploy, or the name appears twice in the container definition; then update the
"8 keys" count above.

**How to verify it worked** (the deploy re-renders the task definition from the secret, so the
deploy *is* the check):

```bash
aws ecs describe-services --region us-east-2 \
  --cluster askwri-app-production-cluster --services askwri-app-production-ingestion-worker \
  --query 'services[0].taskDefinition' --output text
# then, with that revision:
aws ecs describe-task-definition --region us-east-2 \
  --task-definition <that-revision> --query \
  "taskDefinition.containerDefinitions[?starts_with(name,'askwri-app-production-ingestion-worker')].environment" \
  --output json
```

Expect 15 names, `PARSE_BACKEND=sonnet`, an `OPENROUTER_API_KEY` present, and no
`MISTRAL_API_KEY` / `WORKER_LLM_MODEL`. Print names, not values.

---

## How a deployed env var actually gets there

```
GitHub Actions secret (JSON blob)
  -> TF_VAR_<...>_secret_env  (deploy-<env>.yml)
  -> terraform apply renders it into the ECS task definition `environment` block
  -> container reads it as a plain env var at start
```

Three sources merge into the container `environment` (see
`terraform/infrastructure/ecs.tf`): terraform-static keys, an optional tfvars
map, and `jsondecode(var.<...>_secret_env)` — the GitHub secret. For the
ingestion worker the secret carries **8 keys** (the live task def's 14 minus 6
terraform-static ones): `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `DATABASE_URL`,
`PARSE_BACKEND`, `AWS_RETRY_MODE`, `AWS_MAX_ATTEMPTS`, `BEDROCK_EMBED_MODEL_ID`,
`BEDROCK_EMBED_BATCH_SIZE`. (`OPENROUTER_API_KEY` replaced `MISTRAL_API_KEY`
when the parser moved to Claude Sonnet 5.5 via OpenRouter, 2026-12-01.)

**Secret scope differs by environment — this is load-bearing:**

| Environment | Secret scope | `gh secret set` form |
|---|---|---|
| qa | **repo-level** (jobs declare no `environment:`) | `gh secret set NAME --repo wri/askwri` |
| production | **`production` environment-scoped** (jobs declare `environment: production`, which shadows the repo secret) | `gh secret set NAME --env production` |

A repo-level write touches **qa only**. Production has its own env-scoped copies
that shadow it. Verified 2026-07-23: there is a `production` GitHub environment
with its own `INGESTION_WORKER_ENV`/`SEARCH_SERVICE_ENV`; there is no `qa`
environment.

---

## Why you cannot durably edit these in the AWS console

The task definition is **Terraform-managed** and re-rendered from the GitHub
secret on every `terraform apply` (which runs on every deploy).

- Task defs are immutable, so a console "edit" creates a **new revision**; point
  the service at it and it takes effect in ~2-5 min (rolling restart, no image
  rebuild). That part works.
- **But the next `terraform apply` overwrites it** with the GitHub-secret value.
  That is any subsequent deploy, including an unrelated one.

For a rotation this is a footgun: rotate in the console, it works for a while,
then a routine deploy silently reverts the worker to the *old* key. If you have
already revoked the old key, the worker breaks with no obvious cause. **The
GitHub secret is the source of truth; change it there.**

### The console flow you actually want exists — via Secrets Manager

If these keys move from the plaintext `environment` block to a **`secrets`
block** (`valueFrom` a Secrets Manager ARN), rotation becomes: edit the value in
the Secrets Manager console, then `aws ecs update-service --force-new-deployment`
(~2 min rolling restart, no task-def change, no terraform, no image build — the
container resolves the secret from the ARN at start). It is Terraform-compatible
(the task def references a stable ARN; the value lives outside TF state, no
drift) and it also closes the plaintext-in-task-def exposure. This migration is
**tracked but not yet done** — see the todos.

---

## Rotation procedure (proven on qa, 2026-07-23)

Two steps live outside anything the agent can do — **create** the new key and
**revoke** the old one both happen in the provider's console. The agent prepares
the secret-rebuild script and verifies the result; the human runs the script
(secret writes are classifier-blocked for the agent).

1. **Create** the new key in the provider console. Use an **org/team key, never
   personal** (qa's original Mistral key was personal — that was debt).
2. **Rebuild the GitHub secret**, values pulled from the live task def, only the
   rotated key swapped, nothing printed. Run in **your own terminal, not the
   Claude `!` prefix** — the new key must not enter the transcript. The script:
   - validates the new key against the provider API (status only) so a typo can
     never reach the worker — for `OPENROUTER_API_KEY` that is
     `GET https://openrouter.ai/api/v1/key` with the key as bearer, checking
     the returned status only;
   - reads the current 8 values from the live task def;
   - rebuilds the JSON by an explicit key allowlist (not subtraction), asserts
     exactly 8 keys and that the rotated value actually changed;
   - writes the correctly-scoped secret (`--repo` for qa, `--env production` for
     prod).
3. **Redeploy** — `gh workflow run deploy-qa.yml --ref qa` (or the prod release
   mechanism). Terraform re-renders the task def from the new secret and forces a
   new deployment.
4. **Verify** (agent, read-only) before revoking anything:
   - Service rolled to the new task-def revision, `rolloutState: COMPLETED`,
     desired == running.
   - The deployed value actually changed — compare the rotated key's SHA-256
     across the old and new task-def revisions (digests only, never the value):
     ```
     aws ecs describe-task-definition --task-definition <family>:<rev> \
       --query "taskDefinition.containerDefinitions[].environment[] | [?name=='OPENROUTER_API_KEY'].value | [0]" \
       --output text | shasum -a 256
     ```
     Different, non-empty digests = the new value is live. (An all-`e3b0c442…`
     digest is the hash of an empty string — a bad query, not a real value.)
   - **Canary**: exercise the key in situ. For a worker key, ingest ONE doc
     (`reingest_all --ids <id>`) and confirm it reaches `done` through the parse
     stage (where the key is used) with clean output. A stable *running* task
     only proves it booted; the canary proves the key works.
5. **Revoke** the old key in the provider console — **only after** step 4 passes.

### qa Mistral rotation — EXECUTED 2026-07-23

Personal key -> org key on qa. New key validated against `api.mistral.ai` before
the secret write; deployed value confirmed changed (task-def rev :4 -> :5,
distinct non-empty digests); worker rolled to :5, `COMPLETED`, 1/1; canary
re-ingest of `2014_the-trillion-dollar-question_3289` reached `done` through the
Mistral parse stage with clean Mistral markdown, 0 `/gid`, cohere chunks, sparse
present, `searchable`. Old personal key cleared for revocation after the canary
— **confirm revocation completed**. Production has no Mistral key at all
(pypdf, no `PARSE_BACKEND=mistral`), so nothing to rotate there.

---

## Gotchas carried from the qa work

- **A stable running task is not proof.** Boot succeeds before the key is
  exercised; only a canary that hits the key path proves it.
- **Digest-compare, never print.** To confirm a deployed secret changed without
  revealing it, pipe the value straight into `shasum` in one command so only the
  digest reaches the operator/agent.
- **Scope is easy to get wrong.** A repo-level `gh secret set` does nothing to
  production (its env-scoped copy shadows it) and vice-versa. Match the scope.
- **Rebuild by allowlist, not subtraction.** Assert the exact expected key count
  before writing — a dropped required key boots the worker into a crash loop
  (same failure class as the VOYAGE_API_KEY finding).
- **`.env.local` fake-MinIO keys are a LOCAL footgun only** (they load via
  `load_dotenv(override=False)` and beat the real `~/.aws` provider). Deployed
  envs use the task role and are immune.

---

## Outstanding rotations

- **OpenAI key** — printed in the same 2026-07-23 pytest leak; present in **both**
  environments' secrets, and the local value originates from the shell profile.
  Same procedure; not yet done. Masking (`SecretStr`, PR #258) stops future
  leaks but does not un-expose the current value.
- **Secrets Manager migration** — the durable fix for both the plaintext-in-task-def
  exposure and console-based rotation. Tracked in the todos.
