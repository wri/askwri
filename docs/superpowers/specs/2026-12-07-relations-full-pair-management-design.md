# Full translation-pair management on document pages

Date: 2026-12-07. Issue: #325. Status: proposed design, awaiting David's approval;
approach-history A/C supplied by the relaying session.
Scope: project-size change to the admin relation query/API and RelationsPanel.
Approach B was chosen by David before this document; that decision is settled.
This commit contains design only. Stage 2 starts with the writing-plans skill
after approval; no product code, scaffolding, or tests are authorized here.

## Intent and why

An admin must be able to inspect and correct every translation-pair relationship
from either document's page. A stored relationship must never become invisible
because its status changed.

On 2026-12-07 an admin unlinked a manually created pair whose direction was wrong.
Unlink changed its status to rejected. Neither UI view fetched rejected rows, but
the undirected unique index still reserved that pair, so manual re-add failed.
PR #578 (`bugfix/relations-revive-rejected-pair`, targeting `qa`) repairs that
dead end by reviving rejected rows in the requested direction and adding a flip
button to confirmed rows. B makes this recovery visible and directly available,
rather than requiring an admin to rediscover the counterpart and re-add it.

Success means an admin can reject, unlink, restore, or correct direction, reload
either document page, and still find the same relation and its applicable actions.
Database conflicts remain legitimate guardrails, with a visible way to investigate
and correct the conflicting relationship.

## Goals, non-goals, and anti-goals

Goals:

- List every relation involving the current document, in either endpoint position,
  including suggested, confirmed, and rejected rows, without a hidden default filter.
- Offer each status's complete action set and explain the consequences of rejection,
  unlink, restoration, and direction changes.
- Keep manual linking and the original-with-confirmed-translations withdrawal warning.
- Preserve row identity, review attribution, audit history, and database invariants.
- Keep the review queue useful without filling it with historical rejected pairs.

Non-goals:

- A separate global pair-management page, bulk actions, history browser, new relation
  types, hard deletion, or automatic conflict resolution.
- A new status, a distinction in storage between rejection and unlink, or a button
  that resets a pair to suggested.
- Suggestion scoring, ingestion changes, retrieval tuning, enabling the translation
  flag, reindexing, or changing the public query contract.
- Data repair scripts, a production rollout, or changes to deployment workflows.

Anti-goals (failures even if the UI technically works): hiding rejected rows behind
an opt-in filter; deleting rows to make linking work; silently replacing another
confirmed original; changing status as a side effect of flip; implying that a
rejected row participates in retrieval; reporting a successful mutation without its
audit record; or making orientation depend on ambiguous radio-button wording.

## Evidence and current behavior

Read before writing this design:

- `src/app/admin/components/RelationsPanel.tsx`: two GETs (suggested and confirmed),
  browser-side document filtering, manual-link form, row actions, and warning.
- `src/db/queries/documentRelations.ts`: `listRelations(status?)` already supports
  all statuses when status is omitted; review already permits flipping and confirming
  rejected rows. Unlink is confirmed-to-rejected. Writes and audits currently use
  separate database calls without a shared transaction.
- `src/app/api/admin/relations/route.ts` and `[id]/route.ts`: authenticated GET/POST
  and PATCH; four existing action names; typed unique-index conflicts become 409s.
- `src/__tests__/relations-panel.test.tsx` and
  `src/__tests__/document-relations-queries.db.test.ts`: existing rendering, actions,
  warning, query lifecycle, and uniqueness conflict coverage.
- `src/db/migrations/1786579200000-Migration.ts`: direction, self-edge check,
  undirected uniqueness, partial confirmed uniqueness, and rejection memory.
- Full four-file diff of PR #578's local branch against `qa`: rejected revival
  keeps the same id, changes source to human, confirms in requested direction,
  stamps reviewer, and retains pair/confirmed conflict handling. Its panel test adds
  both suggested and confirmed flip buttons.
- `docs/document-management.md` §12, `search-service/worker/relate.py`,
  `search-service/app/translation_pairs.py`, and existing route DB tests corroborate
  ownership, suppression, retrieval, and API behavior.

This feature branch currently predates #578. Implementation must incorporate its
final merged behavior through the normal branch workflow, preserving its regression
tests. This design does not claim that the bugfix is merged or deployed.

## Constraints and semantic decisions

1. App tier owns human mutations of `document_relations`. Keep Node query helpers
   and authenticated admin routes as the write boundary. The worker's existing,
   limited role remains inserting system suggestions, never overwriting review.
2. Direction is `document_id = translation`, `related_document_id = original`.
   Show both roles explicitly, independent of which document page is open.
3. `UQ_document_relations_pair` reserves one row per unordered pair **per relation
   type**, across every status. For today's `translation_of` pairs this means one
   row per pair ever while both documents exist. The existing document FK cascade
   is unchanged. Flip, restore, and manual revival update that row; no duplicates.
4. `UQ_document_relations_confirmed` allows at most one confirmed original for each
   translation (`document_id`, for `translation_of`). An original may have multiple
   translations. Enforce using the database index, including during flip/restore;
   do not replace an existing confirmed relationship automatically.
5. **Design call: retain rejection memory.** Both Not a pair and Unlink leave a
   rejected row that suppresses automatic re-suggestion in either direction. B
   changes visibility and human recoverability, not this meaning. Restoring is an
   explicit human override to confirmed, never permission for the worker to retry.
   Flip on a rejected row preserves rejection and suppression. No purge/reset action.
   Explain this beside rejected rows; do not infer whether rejection came from
   unlink by looking at source or reviewer fields.
6. Only confirmed edges affect retrieval, under the existing feature flag. Confirm,
   restore, unlink, and confirmed flip can affect the next query when enabled;
   suggested/rejected flip cannot. Do not change the flag or search service.
7. Every successful mutation must commit a `relation_review` audit row for the same
   relation id, with reviewer and accurate before/after state. **Design call:** use
   one transaction for state change plus audit and lock the existing row before
   reading its before-state. An audit failure rolls back the mutation. Apply this
   guarantee to review, unlink, manual create, and manual revival. Keep the existing
   audit conventions (`source=human`, reviewer in before payload); include changed
   source/direction/status and review metadata in snapshots. No success audit for
   a rejected request. Handle unique violations outside failed transaction scope;
   #578's insert-then-revive path needs a rollback/savepoint before further SQL.
8. PRs target `qa`, never `main`. Docs-only commits deploy nothing. This run neither
   pushes nor merges nor deploys. Implementation later follows the repo's QA flow.

## Approaches

**B — full pair management on the document page (chosen by David).** Extend the
existing RelationsPanel so either document page shows all statuses and all
applicable actions. It keeps recovery where admins already inspect and link docs,
reuses the existing row/actions model, and makes invisible states impossible in
that workflow. Tradeoff: document pages show historical rejected pairs and need
clear status explanations; this is intentional.

**A — rejected as a visible, actionable queue state (not selected).** Add a
"Rejected" filter to the global review queue; rejected rows list with Confirm
(restore) and flip actions, reusing the existing PATCH actions unchanged.
Smallest change, no new API surface — but recovery happens in the global queue,
not on the document page where the admin is actually working, and the queue was
deliberately kept free of historical rejected rows.

**C — recovery-only messaging (not selected).** Keep rejected rows invisible by
design (pure don't-re-suggest memory), but make every 409 self-healing: when
re-add hits a rejected pair, the error itself offers a one-click "Revive this
pair" fix in the requested orientation. Smallest of all — but admins still
cannot see what is lurking, which is the knowledge gap that caused the incident.

B was chosen because it removes invisible states by construction and puts
correction where admins already inspect and link documents, at the cost of the
larger UI surface and historical rejected rows on document pages. The narrow
recovery implemented by #578 (revive-on-re-add, confirmed flip) already covers
part of C's substance and ships independently of this design.

## API and query design

**Design call:** extend the existing GET, rather than adding a second endpoint.

| Request | Result |
|---|---|
| `GET /api/admin/relations?docId=<uuid>` | All statuses involving that document as either endpoint |
| `GET /api/admin/relations?docId=<uuid>&status=rejected` | Intersection of document and status filters |
| `GET /api/admin/relations?status=suggested` | Existing global status-filtered list |
| `GET /api/admin/relations` | Existing all-status global list |

Retain the `{ ok: true, relations: RelationRow[] }` response and both joined document
summaries. Extend `listRelations` with an optional document filter while preserving
existing `listRelations(status?)` callers (a second optional argument is sufficient).
Parameterize values. Parenthesize the endpoint OR before AND-ing status; unrelated
rows must never leak through the second endpoint. Sort `created_at DESC, id DESC`
for deterministic ordering. No pagination or arbitrary limit may silently truncate
a document's relations in this change. A valid document id with no relations returns
an empty list. Validate a supplied docId as UUID and status as one of the three
supported values; invalid/empty supplied filters return 400, not a global fallback.
Keep identity checks and database initialization conventions.

Reuse PATCH `{ action: 'confirm' | 'reject' | 'flip' | 'unlink' }`. No restore endpoint:
Restore pair sends `confirm` for the existing rejected row and retains its current
orientation. Review actions retain source/confidence/signals as provenance; a system
suggestion restored by PATCH remains source=system with a human reviewer. Manual
POST retains #578's behavior: rejected revival sets source=human, preserves evidence
and id/createdAt, and takes the explicitly requested orientation. Label source as
“Source” rather than “suggested by” so this difference is understandable.

| Current status | Visible action | Result |
|---|---|---|
| suggested | Confirm pair | confirmed |
| suggested | Not a pair | rejected |
| suggested | Flip direction | suggested, endpoints swapped |
| confirmed | Unlink | rejected |
| confirmed | Flip direction | confirmed, endpoints swapped |
| rejected | Restore pair | confirmed in displayed direction |
| rejected | Flip direction | rejected, endpoints swapped |

**Design call:** enforce this transition table at the write boundary. Return 409
with an actionable message for a stale/inapplicable action, 404 for a missing row,
400 for an unknown action, and existing typed 409s for uniqueness conflicts. A
concurrent admin change is evaluated against the locked, current state; clients
refresh and retry intentionally. Do not promise broader optimistic concurrency
protection or add a version column. Two valid consecutive flips can still cancel
each other, as with the existing command model.

POST still creates fresh confirmed human pairs or revives rejected pairs; suggested
and confirmed duplicates remain 409s. Change pair_exists copy from “review it in the
queue” to “A relation for this pair already exists. Review it in this document's
Relations panel.” On the document page, refresh after a conflict so that row is
visible. Confirmed-original conflict copy should explain that the translation
already has a confirmed original and direct the admin to that translation's document
page. Both endpoint titles/ids are links to their document pages, so any conflicting
relationship can be inspected even if it is not attached to the current page.

## Panel behavior and text sketches

With `docId`, fetch once using the document-filtered all-status GET. Render one
list with explicit badges and no status hiding. Retain creation ordering so an
action does not reorder the row. Show roles, titles (external id fallback), language
(unknown fallback), external ids, source, confidence/signals when present, and
last reviewer/time when available. Mark the current document “this document”.

```text
Relations
[suggested]
Original:    [zh] Original title (original_ext) [open document]
Translation: [en] Translation title (translation_ext) — this document
[Flip direction] [Confirm pair] [Not a pair]
Source: system · confidence 0.98 · title 0.98 · embed 0.72

[confirmed]
Original:    [es] Original title (original_ext)
Translation: [en] Translation title (translation_ext) — this document
[Flip direction] [Unlink]
Source: human · Reviewed by admin at <time>

[rejected]
Original:    [zh] Original title (original_ext)
Translation: [en] Translation title (translation_ext) — this document
Inactive. This pair will not be suggested again automatically.
[Flip direction] [Restore pair]
Restore confirms the pair in the direction shown above.
Source: system · Reviewed by admin at <time>
```

Unlink and reject leave their row visible as rejected. Flip updates roles and
titles together; flip on rejected does not restore. Restore updates the badge and
actions to confirmed. Use accessible visible action names; a decorative arrow may
accompany “Flip direction”. Reuse existing admin buttons, Flash, and status styling.
Do not add relation statuses to the document lifecycle glossary merely for color.

```text
Relations
Loading relations…

Relations
No translation-pair relations for this document.
[manual-link form]

Relations
Could not load relations. [Retry]
[manual-link form disabled until a successful load]

Relations                         (during refresh failure)
[last successfully loaded rows; actions disabled]
Relations could not be refreshed. [Retry]
```

**Design call:** serialize mutations within one mounted panel. Disable all row
actions and manual submission while a request and its reload are pending, preventing
double submission and conflicting panel reloads. On success, use the returned row
to show the new state, then refresh; distinguish a committed action whose refresh
failed from a mutation failure. Retain last successful data on refresh failure and
disable writes until Retry succeeds. Initial loading/errors must not masquerade as
an empty list. Prevent an old docId request from overwriting a newer document's
state. On an action error, retain the row and display the server message; refresh
on conflict. A failed manual link retains the input. Clear it only after success.

```text
Link a translation pair manually
Counterpart external id: [                         ]
(•) This document is the translation; counterpart is the original
( ) This document is the original; counterpart is the translation
[Link]
```

These labels explicitly match POST fields: first option sends docId as
translationDocId; second sends docId as originalDocId. Preserve exact external-id
lookup behavior in this feature; no search-picker redesign. Prevent linking a
document to itself and give a clear error, retaining the database check as backstop.

The withdrawal warning appears only when this document is the original of at least
one confirmed relation. Recompute it after every returned state and refresh,
including flip, unlink, and restoration; rejected/suggested rows never trigger it.

Without `docId`, retain the review queue's suggested plus confirmed lists and omit
rejected history and the manual form. Keep suggested confirm/reject/flip and #578's
confirmed flip/unlink. Shared row rendering follows the same action table. B does
not expand the global queue's scope.

## Verification required in Stage 2

Query-level DB tests in `document-relations-queries.db.test.ts` must prove:

- All-status document filtering includes both endpoint orientations, excludes
  unrelated rows, composes with status, returns empty correctly, and joins both docs.
- Reject/unlink/restore/flip preserve id and expected status/direction; rejected
  flip retains suppression and review metadata is stamped. Keep #578's same-row,
  opposite-direction manual revival regressions and suggested-duplicate conflict.
- Confirm/restore/manual revival/confirmed flip respect the partial confirmed index;
  a conflict changes neither row state nor its audit history. Reverse-direction
  duplicates cannot create a second row. Originals may still have many translations.
- Each successful action has a scoped audit assertion against that relation's id
  and before/after values, rather than the current global count assertion. Audit
  failure rolls back state. Concurrent requests preserve index/audit consistency.
  Isolate fixtures and clean audit rows for every created relation.

Panel tests in `relations-panel.test.tsx` must use stateful responses, not only
assert PATCH payloads. Cover all three statuses on one document page; every action
in the table; a rejected row remaining visible through reload after unlink/reject;
restore and rejected flip; confirmed flip; warning changes; both manual directions;
the incident sequence (wrong direction → unlink → flip rejected → restore, same id).
Also cover manual revival fallback, conflict refresh/error, loading/empty/retry,
busy disabling, refresh failure after committed success, and no rejected history in
the global queue. Scope button assertions to a row when labels repeat.

Extend `admin-relations-routes.db.test.ts` for docId/status intersection and input
validation, auth preservation, rejected confirmation/flip, invalid-state conflict,
and existing uniqueness 409s. Existing DB tests skip without DATABASE_URL: a skipped
suite is not validation. Run against the local test database, never production.
Stage 2's plan selects exact fixtures, concurrency mechanics, and appropriate
lint/type/test commands. No tests run or written for this design-only commit.

## Left to the builder

After approval, use writing-plans to produce the implementation sequence and TDD
checks. The builder chooses helper extraction, transaction/locking mechanics,
request cancellation, timestamp formatting, and precise spacing/accessibility
details within existing conventions. No schema migration is expected. If measured
query performance later requires an index or pagination, surface that as a separate
scope decision; do not quietly truncate the list. Update the as-built admin docs
with this behavior during implementation and open any implementation PR against qa.

## Builder self-check

Re-read as a software engineer asked to plan without contacting the author, using
`builder-check-prompt.md` from the brainstorming skill. No subagent was used, per
the stage-1 instruction.

**Answered by existing context, now explicit above:** which direction is stored;
whether rejection/unlink deletes; whether rejected rows suppress suggestions;
which tier writes; what #578 contributes; uniqueness conflict behavior; why global
queue scope stays unchanged; approval and qa-only landing requirements.

**Minor questions settled as design calls:** server-side docId filtering with
backward-compatible query calls; all-status/no-pagination document view;
restore via confirm; preserve review provenance versus manual source=human;
status action table and stale-state 409s; atomic audited writes; deterministic
ordering; serialized UI writes; failed-refresh handling; unambiguous manual labels;
no suggested-reset or purge action. These are author calls for David to review,
not decisions attributed to him.

**THEIRS:** no unresolved product behavior question is required to plan B. The
historical descriptions of A and C remain a documentation question for David;
the supplied context cannot answer it. Add their actual summaries and tradeoffs
before treating the approach-history section as complete. Approval of this full
design remains required before Stage 2.
