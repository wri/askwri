# Users and Sessions: Identity Foundation — Design

Date: 2026-12-08 · Status: approved in brainstorm, pending written-spec review

## Context

AskWRI has no notion of end users. The `users` table holds admin/editor staff for the
document-management system (DMS): username/password login, a `jose` HS256 JWT cookie
(`askwri_session`, 7 days), per-request DB revalidation in `src/lib/auth/identity.ts`.
The research UI (`/results`, the answer modal, `/experts`) is anonymous and stateless.
Query logs and thumbs feedback carry no user or session column.

Prior decisions this spec bounds:
- 2026-06-09 doc-mgmt design: "internal-only tool; username/password (no SSO) ... behind a
  swappable auth interface". This spec performs that swap for staff.
- 2026-10-01 MCP surface design §5: "No per-person identity, by decision." Unchanged for
  MCP. This spec adds per-person identity to the web app only.

The product vision (`docs/AskWRI-Product-Vision-2026-2028.docx`) assumes identity for H1/H2
features: the judgment loop from named experts, permalinks, dossiers, workspaces. This
spec is the foundation those build on. Beyond attribution, nothing consumes identity yet.

## Decisions

| Decision | Choice |
|---|---|
| Scope | Foundation: one identity model for the research UI and admin |
| IdP | Microsoft Entra ID, OIDC authorization code + PKCE, single-tenant, in-app with `openid-client` v6 + the existing `jose` session |
| Who can sign in | Entra "Assignment required" on the enterprise app, assigned to a WRI staff group (IT-managed). B2B guests are excluded by assignment, not by our code |
| Anonymous use | Research UI stays fully usable signed-out. Nothing new is recorded for anonymous use |
| Signed-in use | `user_id` stamped server-side on query logs and feedback |
| Retention | Attribution kept indefinitely; no erasure path; no launch gate. Accepted risk, see "Risks accepted" |
| Admin | Also via SSO. Roles live in our DB. Password login stays as break-glass and for local dev. `ADMIN_API_TOKEN` unchanged |
| Roles | `member` < `editor` < `admin`. Editors manage the DMS and are also regular research users |
| Existing accounts | No linking. SSO creates new rows; an admin promotes them; old password rows are deactivated |

## 1. Data model and roles

### `users` (one migration)

- Add `entra_oid text NULL UNIQUE` and `display_name text NULL`.
- `password_hash` becomes nullable.
- `role` keeps its default `'editor'`. Add `CHECK (role IN ('member','editor','admin'))`.
  No existing row changes. Before applying, confirm on qa and production that every row
  satisfies it: `SELECT role, count(*) FROM users GROUP BY role` via `with-remote-env.sh`.
- First SSO sign-in inserts a row with `role = 'member'` set explicitly, `entra_oid = oid`,
  `username` = `preferred_username`, `email` = the `email` claim (display only, never used
  for lookup or authorization), `display_name` = `name`, `password_hash = NULL`.
- If the `username` insert collides with an existing row (for example a password account
  whose username equals the UPN), suffix it (`jdoe@wri.org#2`) rather than failing the
  sign-in. `username` is a display handle for SSO rows; `entra_oid` is the key.

### Attribution columns

Add `user_id uuid NULL REFERENCES users(id)` and an index on `user_id` to:
`cite_mode_query_logs`, `answer_mode_query_logs`, `experts_mode_query_logs`,
`cite_mode_feedback`, `answer_mode_feedback`. No `ON DELETE` action: users are deactivated,
never deleted. The legacy `user_feedback` table has no entity and no writer; untouched.

### Role enforcement

- `SessionPayload.role` (`session.ts`) and `AdminIdentity.role` (`identity.ts`) widen to
  `'member' | 'editor' | 'admin'`. `verifySession` accepts all three.
- `identity.ts` currently maps every non-admin DB role to `editor`
  (`user.role === 'admin' ? 'admin' : 'editor'`). Replace with an exact mapping; an
  unrecognized role resolves to no identity.
- `requireIdentity(req)` with no role argument means editor-or-higher. This preserves all
  39 existing editor-level callers. `requireIdentity(req, 'admin')` is unchanged.
- New `getViewer(req)`: any signed-in user (member or above) or null. Used by the public
  log/feedback routes and `/api/auth/me`.
- `proxy.ts` revalidates the role against the DB for `/admin/*` pages (the Next 16 proxy
  runs on the Node runtime). A `member` is sent to a "no admin access" page, which the
  proxy matcher exempts. Every `/api/admin/*` handler already calls `requireIdentity`
  itself, so members get 403 there regardless of the proxy.
- Users API and UI accept `member`: validation in `src/app/api/admin/users/route.ts` and
  `src/app/api/admin/users/[id]/route.ts`, the types in `src/db/queries/users.ts`, and the
  role `<select>` in `src/app/admin/users/page.tsx` (today a member row would render as
  "admin"). The last-admin guard treats demotion to `editor` or `member` as an admin
  demotion. The users list gains a role filter defaulting to editor + admin, since every
  staff member who signs in adds a row.

## 2. Sign-in flow

### Routes (`src/app/api/auth/`)

1. `GET /api/auth/login?returnTo=…`
   - Generate PKCE verifier, `state`, `nonce`; store in a 10-minute, httpOnly, signed,
     `SameSite=Lax` cookie `askwri_oidc`.
   - Redirect to the tenant-specific Entra authorize endpoint, scopes `openid profile email`,
     `response_mode=query` (form_post would drop the Lax cookie).
   - `returnTo`: parse with `new URL(returnTo, APP_BASE_URL)` and accept only if the origin
     equals `APP_BASE_URL`'s; otherwise `/`. Do not reuse the prefix check in
     `src/app/admin/login/page.tsx` (browsers strip tab/newline, so `/\t/evil.com` passes
     a prefix test).
2. `GET /api/auth/callback`
   - Verify `state`. Build the current URL from `APP_BASE_URL` + path + query, never from
     `req.url` (behind the ALB it is the internal `http://` address, which breaks the
     `redirect_uri` match).
   - Exchange the code with the PKCE verifier and client secret. Validate the ID token:
     issuer (tenant configured as its GUID, matched exactly), audience, `nonce`.
   - Resolve the user (below), issue `askwri_session`, clear `askwri_oidc`, redirect to
     `returnTo`.
   - Any failure → redirect to `/?signin=failed`. No token or claim detail in the URL or
     logs.
3. `POST /api/auth/logout` clears `askwri_session`. No Entra global sign-out. The existing
   `/api/admin/auth/logout` stays.
4. `GET /api/auth/me` returns `{ displayName, role }` or 401, via `getViewer`. The research
   header uses it; `/api/admin/auth/me` keeps refusing members.

### User resolution

1. A row with `entra_oid = oid` exists → use it.
2. Otherwise insert a `member` (section 1). The unique index on `entra_oid` makes racing
   first sign-ins converge: on conflict, re-select by `oid`.

Always refresh `display_name` and `last_login`. `active = false` → refuse sign-in.

No other matching. `email`, `preferred_username` and UPN are mutable and reissuable;
Microsoft's guidance is never to use them for authorization.

### Existing staff accounts

Password accounts and SSO accounts are separate rows. Bootstrap:
1. Each editor/admin signs in once via SSO and appears as a `member`.
2. An existing password admin promotes them on the Users page.
3. The admin deactivates their old password rows. Historical `audit_log` entries stay
   attached to the old rows.
4. One break-glass password admin is kept active.

### Password login hardening

`bcrypt.compare` on a null `password_hash` throws, which 500s and reveals the username
exists. `src/app/api/admin/auth/login/route.ts` treats a null hash like a missing user
(compare against `DUMMY_HASH`, return invalid credentials).

### Session

Same `askwri_session` cookie, same 7-day TTL. Per-request DB revalidation in
`getIdentity` (and now the proxy) means deactivation and role changes apply immediately.
One cookie serves the research UI and admin.

### UI

- Research header: "Sign in" when signed out; display name and "Sign out" when signed in.
- `/admin/login`: "Sign in with Microsoft" above the password form. It passes the proxy's
  `next` through as `returnTo`.

### Configuration

- `ENTRA_TENANT_ID` (GUID), `ENTRA_CLIENT_ID`, `ENTRA_CLIENT_SECRET`, `APP_BASE_URL`.
- They travel the existing path: the GitHub secret `ASKWRI_APP_ENV` (JSON), decoded by
  Terraform into the task definition's `environment` (`terraform/infrastructure/ecs.tf`).
  This means the client secret is plaintext in the task definition, the same exposure
  `SESSION_SECRET` and DB credentials already have. Moving to ECS `secrets`/`valueFrom` is a
  separate piece of work. `try(jsondecode(...), {})` silently drops every secret on a JSON
  typo: validate the JSON before saving the GitHub secret.
- Unset → SSO buttons hidden, SSO routes 404, password login as today.
- `openid-client` v6 and `oauth4webapi` are ESM-only: add both to `transpilePackages` so
  next/jest can import them.

### Needed from WRI IT

- An app registration (single-tenant) with redirect URIs `https://qa.askwri-app.org/api/auth/callback`
  and `https://www.askwri-app.org/api/auth/callback` (plus localhost if wanted).
- A client secret, and a calendar reminder before it expires (Entra caps secrets at 24
  months). Password break-glass covers a lapse.
- "Assignment required" on the enterprise app, assigned to the staff group.

## 3. Attribution

### Existing defect, fixed here

Four of the five routes (`cite-mode-query-logs`, `answer-mode-query-logs`,
`cite-mode-feedback`, `answer-mode-feedback`) pass the request body into `repo.create`.
Because `repo.save` updates a row when given its `id`, anyone can overwrite any existing
log or feedback row today; integrity of existing rows is not assured. With a `user_id`
column, a client could also forge attribution. `experts-mode-query-logs` already
allowlists its fields.

### Write path, all five routes

- Build the insert from an explicit per-table field allowlist; ignore everything else,
  including `id`, `user_id` and timestamps.
- Set `userId` server-side from `getViewer(req)`; null when anonymous.
- Reject cross-origin writes: require the `Origin` header to equal `APP_BASE_URL`'s
  origin. qa and production are same-site, so a Lax cookie would otherwise ride a POST
  from one to the other.
- Respond `{ id }` only and stop `console.log`-ing the full record (keeps attribution and
  query text out of CloudWatch). No client reads more than `res.ok` from these responses.
- Client code unchanged.

### Visibility

DB-only in v1; there is no admin UI for per-user activity. Note that DB credentials sit in
the task definition's plaintext environment (`with-remote-env.sh` reads them there), so in
practice anyone with ECS describe rights in the account can read attribution, not only
app admins.

### Environments and existing rows

`clone-corpus.sh` and the qa→prod mirror never copy `users` or the telemetry tables, so
attribution stays per-environment and the new FKs cannot break corpus copies. The
migration adds nullable columns only; existing log rows stay anonymous; no backfill.
MCP stays unattributed.

## 4. Testing and rollout

### Tests (Jest)

- Roles: a `member` never passes `requireIdentity()`, never reaches `/admin` or
  `/api/admin/*`; an unrecognized role resolves to no identity; editor and admin access is
  unchanged (existing auth tests stay green unmodified); the last-admin guard blocks
  admin → member; a promotion takes effect on the next `/admin` request without re-login.
- Resolution: existing `oid` → same row; new `oid` → new `member`; a username collision
  suffixes instead of failing; a concurrent insert conflict re-selects; inactive refused.
  A token whose `email` matches an existing editor's row still creates a new member.
- Callback fails closed on: `state` mismatch, wrong `nonce`, wrong issuer, expired
  transaction cookie, off-origin `returnTo` (including `//evil.com`, `/\t/evil.com`,
  `https://evil.com`). ID tokens are signed in-test against a local JWKS; no Entra calls.
- Password login with a null `password_hash` returns invalid credentials, not 500.
- Attribution: forged `user_id` / `id` in the body are ignored; an existing row cannot be
  overwritten; signed-in POST gets the right `user_id`; anonymous gets null; wrong
  `Origin` refused; response is `{ id }` only.
- Migration up/down round-trip in the DB-backed suite (`local-bootstrap.sh`).

### Rollout

The `qa` deploy runs no migrations and deploys on merge. Code that maps the new `users`
columns fails every user lookup against the old schema, which locks out admin entirely.
The migration therefore goes first.

1. Confirm the `CHECK` holds on qa and production (section 1).
2. Apply the migration to qa RDS from the branch (`with-remote-env.sh qa npm run
   migration:run`). The old code keeps working against the new, purely additive schema.
3. Merge to `qa` with the Entra variables unset. Ships: role hardening, log-route
   allowlist and Origin check, null-hash login fix. SSO hidden.
4. WRI IT creates the app registration, secret and assignment.
5. Add the Entra variables to `ASKWRI_APP_ENV` for qa and redeploy. Verify with real
   accounts: a new member is created; a member is refused at `/admin`; an admin promotes
   an editor and the change applies without re-login; attribution rows appear; a
   non-assigned account is refused by Entra.
6. Production via `docs/runbooks/production-release.md` (migration before deploy), then
   repeat step 5's checks.

### Rollback

- Disable SSO: remove the Entra variables from `ASKWRI_APP_ENV` and redeploy. SSO routes
  404; password login works. Leave the columns in place.
- Do not roll back by reverting the image once `member` rows exist: the old `identity.ts`
  maps any non-admin role to `editor`, so members would gain editor access. If the old
  image must run, first set every `member` row to `active = false`.

## Risks accepted

- **Indefinite retention of attributed staff queries.** No retention job, no per-person
  erasure path, no privacy/HR launch gate. Raised in review: GDPR storage limitation and
  notice obligations if WRI has EU staff (e.g. WRI Europe), and possible works-council
  consent for employee monitoring in the Netherlands. This diverges from the product
  vision's "aggregate reporting only, short retention". Decision: accepted as-is for now;
  revisit before any external users and before building any per-user activity view.
- **Secrets in plaintext task-definition environment**, including the new client secret.
  Pre-existing pattern; tracked separately.
- **`role` default stays `'editor'`.** Every code path sets the role explicitly, but a
  future insert that omits it would create an editor. Kept by decision; the CHECK
  constraint bounds the values.

## Out of scope

Anonymous sessions, per-user activity UI, retention jobs, MCP OAuth (note: MCP clients now
prefer Client ID Metadata Documents, so Entra's lack of dynamic client registration is not
the deciding factor there), partner/external identity, conversation and history features.
Each is a follow-up spec on this foundation.
