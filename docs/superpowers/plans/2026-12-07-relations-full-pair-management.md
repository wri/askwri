# Relations Full Pair Management Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every translation-pair relation inspectable and correctable from either document page, preserving identity, rejection memory, and atomic audit history.

**Architecture:** Extend the existing query and authenticated routes; keep database invariants as the conflict authority. Execute each mutation and its audit through one transaction manager, locking existing rows before state validation. Keep the global queue's scope, while the document panel loads all statuses and serializes writes through refresh.

**Tech Stack:** Next.js 16 App Router, React 19, Chakra UI, TypeScript, TypeORM 0.3, PostgreSQL, Jest 29, Testing Library.

**Spec:** `docs/superpowers/specs/2026-12-07-relations-full-pair-management-design.md`

## Global Constraints

- David approved the spec; its stale approval/#578 branch-history paragraphs are historical. This branch already includes #578. Preserve its regressions; do not reopen design decisions.
- App tier owns human mutations of `document_relations`; the worker only inserts system suggestions and never overwrites review.
- Direction is `document_id = translation`, `related_document_id = original`.
- No schema migration, hard deletion, new status, pagination, silent limit, worker/search-service change, feature-flag change, or public query-contract change.
- `UQ_document_relations_pair` reserves one unordered pair per relation type across all statuses. `UQ_document_relations_confirmed` permits at most one confirmed original per translation; originals may have many translations.
- Rejected rows suppress worker re-suggestion in either direction. Only confirmed edges affect retrieval under the existing feature flag.
- Every successful mutation commits its `relation_review` audit row transactionally; failed requests commit neither state nor success audit. Preserve reviewer-in-before and `source='human'` audit conventions.
- Review preserves source/confidence/signals; manual revival sets source=human while retaining id/createdAt/evidence. Flip preserves status.
- PRs target `qa`, never `main`. No push, merge, or deploy is part of this plan.
- Use repository Prettier: single quotes, JSX single quotes, no semicolons, trailing commas, 80 columns. No dependency additions.
- Execute with `superpowers:executing-plans`, its task briefs/ledger and RED→GREEN completion gates. Read its required TDD/verification skills at execution time.
- All commands below run from the worktree root. DB tests require the local `DATABASE_URL`; before every DB Jest invocation use `set -a && source ../../.env.test.local && set +a`. A skipped DB suite is not validation. Do not print env values or use production.
- Do not run `import-documents.db.test.ts` or `admin-documents.db.test.ts`: both fail pre-existing on qa. Do not chase those failures or use an unfiltered full-suite command.

## Review Focus

1. Two admins reject the same suggestion concurrently: evaluate locked current state; exactly one success/audit and one invalid-state conflict — Task 2, `serializes competing rejects against current state`.
2. An insert loses an unordered-pair race: recover only after rollback, preserve one id and no orphan audit — Task 3, `concurrent reverse manual creates leave one row and one audit`.
3. A delayed response from an old document arrives after navigation: it must change neither rows nor error/busy/form state — Tasks 5/6, `ignores old document loads` and `ignores old document mutation completion`.
4. A mutation commits but its reload fails: show returned state and a committed-success notice, retain data, disable writes until Retry — Task 6, `keeps committed state when refresh fails`.
5. Empty or repeated supplied query filters accidentally broaden a request: reject with 400, preserving auth-first behavior — Task 4, `rejects empty malformed and repeated filters`.

---

## File map and execution conventions

Modify `src/db/queries/documentRelations.ts` for list filtering, transition rules, transaction-local helpers and atomic writes; do not introduce a second query module. Modify both relation routes for validation/conflict responses. Modify `src/app/admin/components/RelationsPanel.tsx` for orchestration/form state; create `src/app/admin/components/RelationPairRow.tsx` for shared display/action rendering. Modify `src/app/admin/lib/api.ts` only to expose HTTP status on errors. Extend the three existing relation test suites; create `src/__tests__/admin-fetch.test.ts` for that shared error contract. Update `docs/document-management.md` §12 with the finished behavior.

DB fixture convention for Tasks 1–4: replace test-order dependencies with fresh per-test documents A–F (unique external ids using `randomUUID()`, searchable status, s3 keys), and independently seeded relations. Track **every** relation id, including direct inserts and helper results. In `afterEach`, delete scoped audit rows first, then relations, then documents; do not depend on cascade to clean audits. Each suite initializes/destroys its own data source as it does today. Keep helpers local to each test file: `seedRelation(translationId: string, originalId: string, status: 'suggested' | 'confirmed' | 'rejected', source?: 'system' | 'human'): Promise<string>`, `raw(id: string): Promise<Record<string, unknown>>`, and `audits(id: string): Promise<Array<{ before: Record<string, unknown>; after: Record<string, unknown>; source: string; entity_id: string; action: string }>>` (ordered by audit id). Seed evidence `{title_similarity: 0.98}` and confidence `0.98`; seed reviewed timestamps only when a test needs them. Test snippets below give exact assertions, with A–F/id referring to these fixtures; they are test bodies/contracts, not alternative production APIs.

### Task 1: Document-filtered relation listing

**Files:**
- Modify: `src/db/queries/documentRelations.ts` (`listRelations`, `toRow`).
- Test: `src/__tests__/document-relations-queries.db.test.ts` (isolated fixtures and listing tests).

**Interfaces:**
- Consumes: existing `RelationRow`, joined `SELECT`, `AppDataSource.query`.
- Produces: `listRelations(status?: string, docId?: string): Promise<RelationRow[]>`; old callers remain valid. `RelationRow.createdAt` and non-null `reviewedAt` remain strings, normalized to ISO via `new Date(value).toISOString()` in `toRow` (pg currently returns Date objects).

- [ ] **Step 1: Write failing listing tests.** Seed A→B suggested, C→A rejected, A→D confirmed, E→F suggested. Give all four the same `created_at='2026-12-07T10:00:00Z'`; sort expected ids descending lexically. Test `lists every status from either endpoint without leaks` and `intersects status and returns an empty list`:

```ts
expect((await listRelations(undefined, A)).map(r => r.id)).toEqual([ab, ca, ad].sort().reverse())
expect((await listRelations('suggested', A)).map(r => r.id)).toEqual([ab])
expect((await listRelations('rejected', A)).map(r => r.id)).toEqual([ca])
expect(await listRelations(undefined, '00000000-0000-4000-8000-000000000000')).toEqual([])
expect((await listRelations('confirmed')).map(r => r.id)).toContain(ad)
expect((await listRelations()).map(r => r.id)).toEqual(expect.arrayContaining([ab, ca, ad, ef]))
const row = (await listRelations('suggested', A))[0]
expect(row.translation).toEqual({externalId: extA, title: 'Title A EN', language: 'en'})
expect(row.original).toEqual({externalId: extB, title: 'Title B', language: null})
expect(row.createdAt).toBe('2026-12-07T10:00:00.000Z')
```

Set A.title_en='Title A EN' and B.title_en=NULL to exercise both joined title paths. Add distinct timestamps in `orders by creation before id` and assert newer-created id first even when its UUID sorts lower.

- [ ] **Step 2: Run RED.** `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations-queries.db.test.ts -t 'lists every status|intersects status|orders by creation'`

Expected: FAIL: extra docId argument/type contract and/or unrelated rows/Date output/order mismatch, not fixture/environment errors.

- [ ] **Step 3: Implement the declared signature.** Build parameterized predicates; document predicate is `(r.document_id = $n OR r.related_document_id = $n)`, combined with status by AND. Order `r.created_at DESC, r.id DESC`; no limit. Normalize timestamps in `toRow`.

- [ ] **Step 4: Run GREEN.** Repeat Step 2 command. Expected: all selected tests PASS, none skipped.

- [ ] **Step 5: Commit.**

```bash
git add src/db/queries/documentRelations.ts src/__tests__/document-relations-queries.db.test.ts
git commit -m "feat: filter relations by either document endpoint"
```

Expected: commit succeeds with only these files.

### Task 2: Locked, audited review and unlink transitions

**Files:**
- Modify: `src/db/queries/documentRelations.ts` (result types, messages, helpers, review/unlink).
- Test: `src/__tests__/document-relations-queries.db.test.ts`.

**Interfaces:**
- Consumes: Task 1's `RelationRow` and timestamp normalization.
- Produces: `RelationConflictReason = 'already_confirmed' | 'pair_exists' | 'invalid_state'`; retain `RelationConflict`, `ReviewResult = RelationRow | null | RelationConflict`, `ManualResult = RelationRow | RelationConflict`.
- Produces: `reviewRelation(id: string, action: 'confirm' | 'reject' | 'flip', reviewer: string): Promise<ReviewResult>` and `unlinkRelation(id: string, reviewer: string): Promise<ReviewResult>`.
- Private helpers reused in Task 3: `getRaw(manager: EntityManager, id: string, lock: boolean): Promise<RelationSnapshot | null>`, `getRelation(manager: EntityManager, id: string): Promise<RelationRow | null>`, `audit(manager: EntityManager, relationId: string, reviewer: string, before: RelationSnapshot | Record<string, never>, after: RelationSnapshot): Promise<void>`. `RelationSnapshot` has `id`, `document_id`, `related_document_id`, `relation_type`, `status`, `source`, `confidence`, `signals`, `created_at`, `reviewed_by`, `reviewed_at` using DB names; timestamps are ISO strings, nullable reviewed fields. Confidence is number|null.

- [ ] **Step 1: Write failing transition/audit tests.** Parameterize `review transition table` over suggested confirm→confirmed, suggested reject→rejected, suggested flip→suggested, confirmed unlink→rejected, confirmed flip→confirmed, rejected confirm→confirmed, rejected flip→rejected. For every case assert:

```ts
expect(result).toMatchObject({id, status: expectedStatus, documentId: expectedTranslation, relatedDocumentId: expectedOriginal, source: 'system', confidence: 0.98, signals: {title_similarity: 0.98}, reviewedBy: 'reviewer-2'})
expect(result.reviewedAt).toEqual(expect.any(String))
expect(result.createdAt).toBe(before.created_at)
expect(await audits(id)).toEqual([expect.objectContaining({entity_id: id, action: 'relation_review', source: 'human', before: {...before, reviewer: 'reviewer-2'}, after: await raw(id)})])
```

Use a result guard (`if (!result || 'conflict' in result) throw ...`) before property access; `raw` normalizes numeric/timestamps to the snapshot contract. `reject/unlink/restore keep one row and rejection memory` runs reject→flip→confirm→unlink, checks same id and scoped audit count 4, then attempts a reverse system suggested INSERT with `ON CONFLICT DO NOTHING RETURNING id` and asserts `[]` and unchanged rejected status. `invalid transitions have no audit` covers confirmed confirm/reject, rejected reject/unlink, suggested unlink: `expect(result).toEqual({conflict:true,reason:'invalid_state'})`, `expect(await raw(id)).toEqual(before)`, `expect(await audits(id)).toEqual([])`. Missing id returns null for review/unlink.

`review and unlink roll back on audit failure` parameterizes all seven successful transitions: spy on `EntityManager.prototype.query`, forwarding every call except `INSERT INTO audit_log` for this fixture's after-snapshot endpoints; throw `new Error('audit unavailable')`. Assert rejection with that message, unchanged raw snapshot, and zero scoped audits; restore spy in finally. Do not add a DB trigger or production test hook.

`index conflicts preserve state and audits` parameterizes suggested confirm and rejected restore with A→B plus confirmed A→C, and confirmed flip A→B with confirmed B→C; assert already_confirmed, raw before unchanged, audits unchanged. `one original accepts multiple translations` confirms A→C and B→C and asserts both present.

`serializes competing rejects against current state`: hold `SELECT ... FOR UPDATE` on id in a dedicated connected QueryRunner transaction. Start two `reviewRelation(id,'reject',...)` calls without awaiting either. Spy/forward manager queries and wait until both attempted the locking SELECT (bounded 5s timeout, no sleeps); release blocker by commit. Assert one rejected result, one invalid_state conflict, one audit with before.status suggested and after.status rejected; stored reviewer equals successful request's reviewer. Always rollback/release blocker and restore spy in finally.

- [ ] **Step 2: Run RED.** `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations-queries.db.test.ts -t 'review transition table|rejection memory|invalid transitions|roll back on audit|index conflicts|one original|serializes competing'`

Expected: FAIL on missing invalid_state, incomplete audits, mutation surviving audit failure, and both concurrent rejects succeeding.

- [ ] **Step 3: Implement transitions and helper signatures.** Use `AppDataSource.transaction(async manager => ...)` (default READ COMMITTED). `getRaw(..., true)` runs `SELECT ... FOR UPDATE` on the relation row alone, before reading/validating state. Validate the seven transitions above; flip is valid in every supported status. Update reviewer/time, read after-state, insert audit and fetch joined result through that same manager before returning. Read before-state only after the lock. Catch/classify unique errors **outside** the transaction callback so PostgreSQL has rolled back; rethrow audit/unknown errors. No writes or audit on missing/invalid-state results.

Set exact conflict messages: pair_exists = `A relation for this pair already exists. Review it in this document's Relations panel.`; already_confirmed = `This translation already has a confirmed original. Open the translation's document page to review its Relations panel.`; invalid_state = `This action is no longer available for the pair's current status. Refresh relations and try again.`

- [ ] **Step 4: Run GREEN.** Repeat Step 2 command, then `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations-queries.db.test.ts`. Expected: PASS, none skipped; replace the old global audit-count assertion with the scoped assertions above.

- [ ] **Step 5: Commit.**

```bash
git add src/db/queries/documentRelations.ts src/__tests__/document-relations-queries.db.test.ts
git commit -m "fix: make relation reviews atomic and state aware"
```

Expected: commit succeeds.

### Task 3: Atomic manual creation and rejected revival

**Files:**
- Modify: `src/db/queries/documentRelations.ts` (`createManualRelation`).
- Test: `src/__tests__/document-relations-queries.db.test.ts` (preserve and strengthen #578 tests).

**Interfaces:**
- Consumes: Task 2's transaction-local helpers, snapshot, result types and conflict classifier.
- Produces: unchanged `createManualRelation(translationDocId: string, originalDocId: string, reviewer: string): Promise<ManualResult>` with atomic insert/revival and audit.

- [ ] **Step 1: Write failing atomic-manual tests.** `manual create audits the full resulting snapshot` asserts confirmed human row, endpoints, reviewer/time, exactly one scoped audit with before `{reviewer:'manual-reviewer'}` and after equal `raw(id)`. Parameterize `manual revival preserves identity evidence and requested direction` for same and reversed A/B orientation; seed rejected system pair and assert:

```ts
expect(result).toMatchObject({id, documentId: requestedTranslation, relatedDocumentId: requestedOriginal, status:'confirmed', source:'human', confidence:0.98, signals:{title_similarity:0.98}, reviewedBy:'manual-reviewer'})
expect(result.createdAt).toBe(before.created_at)
expect(await audits(id)).toEqual([expect.objectContaining({before:{...before,reviewer:'manual-reviewer'},after:await raw(id)})])
```

`manual create and revival roll back on audit failure` uses Task 2's scoped manager-query injection; for creation assert no pair in either direction and no audit referencing fixture endpoints; for revival assert exact before snapshot and no audits. `manual conflicts change nothing` covers suggested duplicate, confirmed duplicate, reverse duplicate, fresh A→B with confirmed A→C, and rejected A→B revived as B→A with confirmed B→C; assert pair_exists for duplicates, already_confirmed for index conflicts, unchanged existing rows/audits, no extra pair.

`concurrent reverse manual creates leave one row and one audit`: begin two manual creates A→B and B→A together via Promise.all. Use a scoped manager INSERT spy with a two-arrival barrier **before forwarding either INSERT** (5s timeout) so both transactions attempt creation. Assert one success and one pair_exists, exactly one unordered row and one audit whose after matches that row. `concurrent manual revivals do not overwrite the winner` uses a blocker row lock and observed two lock attempts as in Task 2; two opposite requests revive the same rejected id, one success and one pair_exists, one audit matching winning direction. Restore all spies and release connections in finally.

- [ ] **Step 2: Run RED.** `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations-queries.db.test.ts -t 'manual create audits|manual revival preserves|manual create and revival roll back|manual conflicts|concurrent reverse manual|concurrent manual revivals'`

Expected: FAIL on incomplete snapshots and state surviving failed audit (retain existing #578 green tests).

- [ ] **Step 3: Implement atomic manual writes.** First transaction: look up unordered translation_of pair using LEAST/GREATEST predicates and `FOR UPDATE`; rejected→revive in requested direction with source human, other existing status→pair_exists. If absent, INSERT fresh confirmed row. Both paths use the same manager for mutation, full snapshot audit and joined result. Existing lookup cannot lock a missing row: on pair_exists unique exception, let the entire first transaction roll back, then run **one new transaction** that locks/rechecks the unordered pair and revives only if currently rejected. Otherwise return pair_exists. Catch confirmed-index errors outside each failed transaction and return already_confirmed. Do not retry other errors; no SQL after a unique error inside an aborted transaction. Avoid parsing UPDATE RETURNING driver tuples by reading the known id through `getRaw` after UPDATE.

- [ ] **Step 4: Run GREEN.** `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations-queries.db.test.ts`. Expected: all tests PASS, none skipped, including original opposite-direction revival and suggested-duplicate regressions.

- [ ] **Step 5: Commit.**

```bash
git add src/db/queries/documentRelations.ts src/__tests__/document-relations-queries.db.test.ts
git commit -m "fix: atomically audit manual relation creation and revival"
```

Expected: commit succeeds.

### Task 4: Validated list filters and route contracts

**Files:**
- Modify: `src/app/api/admin/relations/route.ts` (GET).
- Modify: `src/app/api/admin/relations/[id]/route.ts` (retain four actions, use widened unlink result).
- Test: `src/__tests__/admin-relations-routes.db.test.ts` (exists; extend, do not create a replacement).

**Interfaces:**
- Consumes: `listRelations(status?: string, docId?: string)`, `ReviewResult` for both review/unlink, `conflictMessage(RelationConflictReason)` from Tasks 1–3.
- Produces: unchanged GET `{ok:true,relations:RelationRow[]}`, POST/PATCH `{ok:true,relation:RelationRow}`, errors `{ok:false,error:string}`. Invalid filters 400; absent row 404; invalid state/unique constraints 409; no auth 401.

- [ ] **Step 1: Write failing route tests.** Adopt isolated fixtures/cleanup above; restore ADMIN_API_TOKEN after suite. `GET intersects both endpoint positions and status` seeds Task 1's four rows and asserts ids exactly `[ab]` for docId=A&status=suggested and set `[ab,ca,ad]` for docId=A; valid unknown UUID returns 200 with `[]`. No-filter/status-only requests retain global semantics and joined summaries.

`rejects empty malformed and repeated filters` parameterizes `docId=`, `docId=nope`, whitespace/SQL-like docId, `status=`, `status=unknown`, `status=CONFIRMED`, `docId=A&docId=B`, `status=suggested&status=confirmed`, `status=&status=suggested`. Assert 400, ok=false, error exactly `docId must be a UUID`, `status must be suggested|confirmed|rejected`, or `docId and status must each be supplied at most once` as applicable. `auth is checked before filters and mutations` invokes GET with bad filters, POST and PATCH without bearer and asserts 401/unauthorized and no changed fixture/audits.

`PATCH restores and flips rejected without changing provenance` asserts 200, same id, rejected flip swaps both summaries/endpoints but keeps rejected/system/evidence, confirm restores current direction with reviewer api-token. `PATCH rejects stale actions` parameterizes Task 2's invalid-state table, asserting 409 and exact invalid_state message with unchanged row/audits. Keep unknown action 400 and absent UUID 404 tests.

`routes preserve uniqueness conflict responses` exercises PATCH confirm/restore/confirmed flip, POST suggested/confirmed/reverse duplicate and conflicting revival. Assert 409 and the exact message selected in Task 2, no additional scoped audit, unchanged snapshots. Keep successful POST and add rejected revival in requested reverse direction, same id/source human.

- [ ] **Step 2: Run RED.** `set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/admin-relations-routes.db.test.ts`. Expected: FAIL on unfiltered docId and invalid supplied filters returning 200; update old conflict-copy assertions to the new exact contract.

- [ ] **Step 3: Implement GET validation before DB initialization, after identity.** Use searchParams.has/getAll; reject duplicate recognized parameters first. Supplied status must match exactly the three values; supplied docId must match case-insensitive canonical UUID regex `/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i` (no trimming or UUID-version restriction). Absent is undefined; empty is invalid; ignore unrelated query parameters. If both values invalid, report docId first. Initialize database and call `listRelations(status, docId)`. PATCH retains action names and maps all conflict results, including unlink, to 409.

- [ ] **Step 4: Run GREEN.** Repeat Step 2 command. Expected: suite PASS, none skipped.

- [ ] **Step 5: Commit.**

```bash
git add src/app/api/admin/relations/route.ts 'src/app/api/admin/relations/[id]/route.ts' src/__tests__/admin-relations-routes.db.test.ts
git commit -m "feat: validate document relation filters and conflict contracts"
```

Expected: commit succeeds.

### Task 5: All-status document display and safe loading

**Files:**
- Modify: `src/app/admin/components/RelationsPanel.tsx` (loading, row extraction, document/global requests).
- Create: `src/app/admin/components/RelationPairRow.tsx` (display and status action table).
- Test: `src/__tests__/relations-panel.test.tsx` (replace payload-only mock).

**Interfaces:**
- Consumes: Task 4's list contract; import `RelationRow` from `@/db/queries/documentRelations` with `import type` only, avoiding server code in the client bundle. Remove the duplicated panel row interface.
- Produces: `RelationAction = 'confirm' | 'reject' | 'flip' | 'unlink'` exported from RelationPairRow; `RelationPairRow({relation, docId, disabled, onAction}: {relation: RelationRow; docId?: string; disabled: boolean; onAction: (id: string, action: RelationAction) => void}): React.JSX.Element`.
- Retains public `RelationsPanel({docId}: {docId?: string} = {})` export/default and the existing withdrawal-warning copy. Row wrapper is `<section aria-label={'Relation ' + relation.id}>` for accessible, unambiguous test scoping.

- [ ] **Step 1: Write failing display/loading tests with stateful fetch responses.** Replace `setupFetchMock`: use a mutable cloned row store, route GET by URLSearchParams, return full rows for POST/PATCH (correct existing mock's mistaken PATCH URL). For each mutation update stored endpoints **and summaries**, status, reviewer/time; GET reloads read this store. Supply deferred promises for specific calls and response status/ok/json matching real fetch. Keep all existing evidence/confirmed-flip regression assertions, scoped with `within(screen.getByRole('region',{name:'Relation '+id}))` (section's accessible name gives region role).

`document loads every status once` seeds three relations attached to doc-t in both endpoint positions plus one unrelated relation. Assert a single GET `/api/admin/relations?docId=doc-t`, no status requests; all three scoped status badges, two document hrefs per row (`/admin/documents/<endpoint UUID>`), roles Original:/Translation:, this document marker on the matching endpoint, Source: system/human, confidence/signals. `renders nullable summaries and UTC review time` sets title/language null and reviewedAt='2026-12-07T10:23:00Z'; assert external-id fallback, `[?]`, `Reviewed by tester at 2026-12-07 10:23 UTC`, `<time datetime='2026-12-07T10:23:00.000Z'>`; no reviewer/time placeholder when both null. Assert rejected explanation and restoration explanation exactly as below. Every row has visible `Flip direction` button; assert suggested Confirm pair/Not a pair only, confirmed Unlink only, rejected Restore pair only, plus Flip in each.

`loading empty and retry are distinct` defers first GET: assert `Loading relations…` and disabled Link, no empty text; reject it: assert `Could not load relations.` and Retry, no empty text. Retry returns `[]`: assert `No translation-pair relations for this document.`, enabled Link, no error/loading. `global queue omits rejected history and form` asserts only the existing suggested/confirmed GETs, no rejected row/form, all applicable queue actions; global empty text remains `No translation-pair suggestions.`.

`ignores old document loads` renders doc A with deferred fetch, rerenders doc B and resolves its GET with B rows, then resolves A GET (mock deliberately ignores abort). Assert only B rows and no old error. Repeat with old GET rejecting; assert no stale error. Unmount case asserts old request signal.aborted=true. `warning uses only confirmed original edges` tests suggested/rejected original, confirmed translation (no warning), and confirmed original (warning).

- [ ] **Step 2: Run RED.** `npx jest --runInBand src/__tests__/relations-panel.test.tsx`. Expected: FAIL on missing rejected row, loading/Retry states, links, visible action labels, and stale-request protection.

- [ ] **Step 3: Implement declared row component and loading behavior.** Move SignalChips into RelationPairRow; use `Record<string, unknown>`. Render explicit role labels and title/external-id links to each UUID endpoint; mark current endpoint `— this document`. Keep existing status/button/Flash styles without modifying StatusChip or lifecycle glossary. Format valid timestamps with UTC ISO slicing as `YYYY-MM-DD HH:mm UTC`, `<time dateTime={iso}>`; display reviewer alone when timestamp absent, time alone when reviewer absent; invalid timestamp omits time (never throws). Rejected copy: `Inactive. This pair will not be suggested again automatically.` and `Restore confirms the pair in the direction shown above.` Source label is `Source:`, replacing `suggested by`. Visible action text must be `Flip direction`, not just an arrow.

In panel introduce separate load state (`loading | ready | error`) and last loaded rows; initial loading and error never show empty copy. Document mode uses one encoded docId GET with no status, global uses existing two GETs. Choose AbortController **plus generation guards**: each load aborts previous GET; each docId effect establishes a scope generation and cleanup invalidates it and aborts; every async state write checks that scope and latest load generation. Ignore AbortError. On doc change clear rows/notices/errors/form and reset readiness; old success/failure cannot modify the new scope. Retry starts a fresh load; failed refresh retains rows but disables all writes until successful retry. Heading `Relations` remains visible in every state. Wire extracted row actions to existing act handler for now; Task 6 strengthens mutation orchestration.

- [ ] **Step 4: Run GREEN.** Repeat Step 2 command. Expected: PASS for this task's tests and retained existing tests. Add invalid reviewedAt case to the nullable-summary test with `expect(...).not.toHaveTextContent('Invalid Date')` and no `<time>`.

- [ ] **Step 5: Commit.**

```bash
git add src/app/admin/components/RelationsPanel.tsx src/app/admin/components/RelationPairRow.tsx src/__tests__/relations-panel.test.tsx
git commit -m "feat: show all document relation states with safe loading"
```

Expected: commit succeeds.

### Task 6: Serialized correction workflows, manual linking, and as-built docs

**Files:**
- Modify: `src/app/admin/components/RelationsPanel.tsx` (mutations/form).
- Modify: `src/app/admin/lib/api.ts` (typed HTTP error).
- Test: `src/__tests__/relations-panel.test.tsx`.
- Create: `src/__tests__/admin-fetch.test.ts`.
- Modify: `docs/document-management.md` (§12.2, §12.5, §12.6).

**Interfaces:**
- Consumes: Task 5's row props/action type, scoped loading, Task 4's mutation responses `{ok:true,relation:RelationRow}`.
- Produces: `AdminApiError extends Error` exported from `src/app/admin/lib/api.ts`, constructor `(message: string, status: number)`, public readonly `status: number`. Retain `adminFetch<T = any>(path: string, init?: RequestInit): Promise<T>` and existing unauthorized redirect behavior. HTTP/application errors throw AdminApiError with existing message and response status; transport errors remain transport errors.
- Panel private handlers: `act(id: string, action: RelationAction): Promise<void>`, `submitLink(): Promise<void>`. Shared synchronous ref gate spans mutation **and refresh**, while state exposes disabled controls. No new public panel API.

- [ ] **Step 1: Write failing workflow/error tests.** In admin-fetch.test.ts assert a 409 response yields `expect(error).toBeInstanceOf(AdminApiError)`, `expect(error.status).toBe(409)`, `expect(error.message).toBe('pair conflict')`; a 200 `{ok:false,error:'bad'}` still throws with status 200; a successful response returns the body. Preserve existing headers/RequestInit signal forwarding with `expect(fetch).toHaveBeenCalledWith(path,expect.objectContaining({signal,headers:expect.objectContaining({'Content-Type':'application/json'})}))`.

In panel tests use Task 5's mutable server and scope **every repeated button assertion to its row**. Parameterize `actions update returned state and survive reload` over all seven spec transitions (suggested confirm/reject/flip, confirmed unlink/flip, rejected confirm/flip). Assert PATCH body action, same region id, expected badge/action set and swapped titles/links/roles for flips; unmount/remount and verify persisted state. Assert source/evidence preserved. `incident sequence keeps the same id` starts confirmed A translation→B original on A's page, unlinks, flips rejected, restores; after each returned row and GET verify exactly one region for same id. Warning absent initially, absent after unlink/rejected flip, present after restore; a subsequent confirmed flip removes it. Rejected rows remain visible after reject/unlink and reload on **either** endpoint page.

`manual directions match their labels` tests both radios against exact-id lookup `/api/admin/documents?search=<encoded trimmed external id>&limit=500` and POST fields:

```ts
expect(JSON.parse(postInit.body)).toEqual({translationDocId: docId, originalDocId: counterpartId}) // first radio
expect(JSON.parse(postInit.body)).toEqual({translationDocId: counterpartId, originalDocId: docId}) // second radio
```

After successful POST assert returned row immediately displayed, input cleared, GET refreshed. `manual revival fallback keeps same id` starts rejected row, submits reverse manual POST, server returns same id confirmed human; assert id, roles, evidence and persisted reload. `manual lookup rejects empty missing and self ids` checks `Enter an external id.`, `No document with external id "<ext>".`, `A document cannot be linked to itself.`; no POST and input retained. Include search results with a substring match before exact match; only exact match may be submitted.

`conflicts refresh without hiding the row or clearing input` parameterizes PATCH/POST 409: show exact server message, retain row/input, perform fresh document GET exposing conflicting row; Retry required if this refresh fails. `mutation failure retains prior state` returns 500 and asserts prior row, server error, no automatic GET, retained manual input. `serializes all panel writes through reload` defers mutation then reload; all row buttons/Link/radios/input disabled throughout, double-click and cross-row click produce exactly one write; controls reenable only after GET completes. Synchronous gate must protect even before React rerenders.

`keeps committed state when refresh fails` returns mutated row then rejects GET; assert updated badge/direction/warning, success notice (`Unlinked.` for unlink), `Relations could not be refreshed.`, Retry, retained rows and disabled writes; no misleading mutation-failure message. Retry success reenables writes without resending PATCH/POST. Cover POST too: successful POST clears input even when reload fails; failed POST never clears it. Resolve PATCH before deferred GET and assert returned state visible **before** GET completion.

`ignores old document mutation completion` starts deferred PATCH on A, rerenders B and successfully loads B, then resolves A PATCH/full row; assert no A row, no A notice/error, B controls ready, no stale A reload. Repeat with old POST lookup completion (no POST may be sent after scope changes) and old POST rejection. Assertions wait for responses to settle using `act`/waitFor, avoiding immediate negative assertions that pass before asynchronous work.

- [ ] **Step 2: Run RED.** `npx jest --runInBand src/__tests__/admin-fetch.test.ts src/__tests__/relations-panel.test.tsx`. Expected: FAIL for missing AdminApiError, returned-row handling, serialization/refresh distinctions and explicit manual labels.

- [ ] **Step 3: Implement error and workflow contracts.** Throw AdminApiError at existing response-error sites in adminFetch, preserving redirect/message/headers. Use `instanceof AdminApiError && err.status === 409` to trigger conflict reload; do not infer conflicts from English message text.

In panel acquire the synchronous busy ref before any row action or manual lookup; release in finally only for the same document scope. Disable **all** row actions/manual controls if not ready, refresh failed, or busy. Keep the gate held through lookup, POST/PATCH and reload. Capture document scope at start; check it after every await and before any further request/state update. Navigation need not undo a mutation already sent, but its completion cannot update the new panel or issue an old-scope reload. Do not abort sent mutations as though that rolls back server work.

On mutation success upsert full returned row by id immediately (global queue drops returned rejected rows), preserving `createdAt DESC,id DESC` order; then reload. Use existing success notices for actions, `Pair restored.` for rejected confirm, `Linked.` for POST. Keep success notice separate from refresh errors. Refresh helper must return success/failure to the caller rather than swallow errors as mutation failures; conflict errors remain visible after successful refresh. Retain successful rows on refresh error and disable writes until Retry. Recompute warning from displayed confirmed rows, including immediate returned state.

Use exact manual labels `This document is the translation; counterpart is the original` (default) and `This document is the original; counterpart is the translation`. Preserve exact external-id search/trim behavior and limit=500, reject self before POST, keep input on every failure, clear only on committed POST success.

Update docs §12 with all-status document list, seven-action table, unchanged queue scope, rejected suppression/restore semantics, explicit direction/source differences, atomic audit, conflicts/links, warning, loading/Retry and successful-mutation/failed-refresh behavior. No ops/flag activation instructions added.

- [ ] **Step 4: Run GREEN and focused branch verification.**

```bash
npx jest --runInBand src/__tests__/admin-fetch.test.ts src/__tests__/relations-panel.test.tsx
set -a && source ../../.env.test.local && set +a && npx jest --runInBand src/__tests__/document-relations.db.test.ts src/__tests__/document-relations-queries.db.test.ts src/__tests__/admin-relations-routes.db.test.ts
npx eslint src/db/queries/documentRelations.ts src/app/api/admin/relations/route.ts 'src/app/api/admin/relations/[id]/route.ts' src/app/admin/components/RelationsPanel.tsx src/app/admin/components/RelationPairRow.tsx src/app/admin/lib/api.ts src/__tests__/document-relations-queries.db.test.ts src/__tests__/admin-relations-routes.db.test.ts src/__tests__/relations-panel.test.tsx src/__tests__/admin-fetch.test.ts
npx tsc --noEmit
npx prettier --check src/db/queries/documentRelations.ts src/app/api/admin/relations/route.ts 'src/app/api/admin/relations/[id]/route.ts' src/app/admin/components/RelationsPanel.tsx src/app/admin/components/RelationPairRow.tsx src/app/admin/lib/api.ts src/__tests__/document-relations-queries.db.test.ts src/__tests__/admin-relations-routes.db.test.ts src/__tests__/relations-panel.test.tsx src/__tests__/admin-fetch.test.ts docs/document-management.md
```

Expected: targeted Jest suites PASS with zero skipped DB suites, eslint exits 0, tsc exits 0, Prettier reports all matched files formatted. Run Prettier --write on these exact changed files before retrying if formatting fails. Establish any existing type/lint failures against the execution BASE and ledger them; do not change unrelated files to force green. Do not run broad DB commands or either excluded suite. Task completion verification is the two Jest commands above combined with `&&` (including env loading before the DB invocation).

- [ ] **Step 5: Commit.**

```bash
git add src/app/admin/components/RelationsPanel.tsx src/app/admin/lib/api.ts src/__tests__/relations-panel.test.tsx src/__tests__/admin-fetch.test.ts docs/document-management.md
git commit -m "feat: complete audited translation pair correction workflows"
```

Expected: commit succeeds with only task files. Follow executing-plans' whole-branch review/ledger process before branch handoff; any later PR base is qa.

## Author self-review (Stage 2 completed)

- [x] **Spec coverage:** Listing/joins/order/no truncation → Task 1; full transition table, metadata, suppression, uniqueness, scoped audits/rollback/concurrency → Tasks 2–3; authenticated validation/status intersection/400/404/409 → Task 4; full display, fallbacks, timestamps, loading/navigation, queue scope → Task 5; every stateful action, incident/revival, warning changes, both manual directions, serialization, conflicts/refresh and docs → Task 6. Every item under the spec's “Verification required in Stage 2” has an owning test. No spec gaps remain.
- [x] **Step scan:** Each task has test assertions, RED command/expected failure, named implementation interfaces, GREEN command and exact commit command. Fixture isolation, cleanup and deferred-request/concurrency mechanics are specified. Tests already green on #578 remain regressions; new assertions provide RED.
- [x] **Type consistency:** listRelations retains optional string status with second optional string docId; unlink now shares ReviewResult with review; invalid_state is in the conflict union/messages; manual cannot return null; timestamps normalize at the DB boundary; the client imports row types only; AdminApiError carries status without changing adminFetch's return type. Row callbacks share RelationAction.
- [x] **Review focus:** All five additional failure modes are pinned to named tests in Tasks 2–6. Navigation coverage includes old mutation and lookup completions, not only old GETs.
- [x] **Proportion:** Six independently testable deliverables; helper bodies are left to the implementer, tests are compact contracts rather than full fixture transcripts. No scaffolding-only task or speculative abstraction.

**Risks flagged:** Transaction-race tests must use two real pool connections and bounded barriers, not timing sleeps; release blockers/spies in finally or a failure can hang the suite. Missing-pair SELECT cannot lock an absent row, so Task 3's rollback-before-retry path is essential. The shared adminFetch change preserves existing Error/message behavior but adds a status-bearing subclass; its focused test guards that contract. The two known qa DB failures are explicitly excluded, so focused green verification does not claim the entire qa suite is green. No product code or tests are written or executed during Stage 2.
