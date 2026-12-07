import { AppDataSource } from '../data-source'
import type { EntityManager } from 'typeorm'

export interface RelationDocSummary {
  externalId: string
  title: string | null
  language: string | null
}

export interface RelationRow {
  id: string
  documentId: string
  relatedDocumentId: string
  relationType: string
  status: string
  source: string
  confidence: number | null
  signals: Record<string, unknown>
  createdAt: string
  reviewedBy: string | null
  reviewedAt: string | null
  translation: RelationDocSummary
  original: RelationDocSummary
}

/** A confirm/flip/manual-create can violate one of two unique indexes. Returned
 * as a typed value (not thrown) so the route can answer 409 instead of 500. */
export type RelationConflictReason =
  'already_confirmed' | 'pair_exists' | 'invalid_state'
export interface RelationConflict {
  conflict: true
  reason: RelationConflictReason
}
export type ReviewResult = RelationRow | null | RelationConflict
export type ManualResult = RelationRow | RelationConflict

const CONFLICT_MESSAGES: Record<RelationConflictReason, string> = {
  already_confirmed:
    "This translation already has a confirmed original. Open the translation's document page to review its Relations panel.",
  pair_exists:
    "A relation for this pair already exists. Review it in this document's Relations panel.",
  invalid_state:
    "This action is no longer available for the pair's current status. Refresh relations and try again.",
}

export function conflictMessage(reason: RelationConflictReason): string {
  return CONFLICT_MESSAGES[reason]
}

/** Map a TypeORM/pg constraint violation to a conflict reason, or null if the
 * error is not one of ours (re-throw by the caller). */
function classifyConflict(err: unknown): RelationConflictReason | null {
  const e = err as {
    driverError?: { constraint?: string }
    constraint?: string
  }
  const constraint = e?.driverError?.constraint ?? e?.constraint
  if (constraint === 'UQ_document_relations_confirmed')
    return 'already_confirmed'
  if (constraint === 'UQ_document_relations_pair') return 'pair_exists'
  return null
}

const SELECT = `
  SELECT r.id, r.document_id AS "documentId", r.related_document_id AS "relatedDocumentId",
         r.relation_type AS "relationType", r.status, r.source,
         r.confidence::float AS confidence, r.signals,
         r.created_at AS "createdAt", r.reviewed_by AS "reviewedBy", r.reviewed_at AS "reviewedAt",
         dt.external_id AS "tExternalId", COALESCE(dt.title_en, dt.title) AS "tTitle", dt.language AS "tLanguage",
         do_.external_id AS "oExternalId", COALESCE(do_.title_en, do_.title) AS "oTitle", do_.language AS "oLanguage"
    FROM document_relations r
    JOIN documents dt ON dt.id = r.document_id
    JOIN documents do_ ON do_.id = r.related_document_id`

const SNAPSHOT_SELECT = `
  SELECT id, document_id, related_document_id, relation_type, status, source,
         confidence::float AS confidence, signals,
         created_at, reviewed_by, reviewed_at
    FROM document_relations`

export interface RelationSnapshot {
  id: string
  document_id: string
  related_document_id: string
  relation_type: string
  status: string
  source: string
  confidence: number | null
  signals: Record<string, unknown>
  created_at: string
  reviewed_by: string | null
  reviewed_at: string | null
}

function toSnapshot(row: any): RelationSnapshot {
  return {
    id: row.id,
    document_id: row.document_id,
    related_document_id: row.related_document_id,
    relation_type: row.relation_type,
    status: row.status,
    source: row.source,
    confidence: row.confidence ?? null,
    signals: row.signals ?? {},
    created_at: row.created_at
      ? new Date(row.created_at).toISOString()
      : row.created_at,
    reviewed_by: row.reviewed_by ?? null,
    reviewed_at: row.reviewed_at
      ? new Date(row.reviewed_at).toISOString()
      : null,
  }
}

function toRow(r: any): RelationRow {
  return {
    id: r.id,
    documentId: r.documentId,
    relatedDocumentId: r.relatedDocumentId,
    relationType: r.relationType,
    status: r.status,
    source: r.source,
    confidence: r.confidence ?? null,
    signals: r.signals ?? {},
    createdAt: r.createdAt ? new Date(r.createdAt).toISOString() : r.createdAt,
    reviewedBy: r.reviewedBy,
    reviewedAt: r.reviewedAt ? new Date(r.reviewedAt).toISOString() : null,
    translation: {
      externalId: r.tExternalId,
      title: r.tTitle,
      language: r.tLanguage,
    },
    original: {
      externalId: r.oExternalId,
      title: r.oTitle,
      language: r.oLanguage,
    },
  }
}

async function audit(
  manager: EntityManager,
  relationId: string,
  reviewer: string,
  before: RelationSnapshot | Record<string, never>,
  after: RelationSnapshot,
): Promise<void> {
  await manager.query(
    `INSERT INTO audit_log (source, actor_user_id, action, entity_type, entity_id, before, after)
     VALUES ('human', NULL, 'relation_review', 'document_relation', $1, $2, $3)`,
    [
      relationId,
      JSON.stringify({ ...before, reviewer }),
      JSON.stringify(after),
    ],
  )
}

export async function listRelations(
  status?: string,
  docId?: string,
): Promise<RelationRow[]> {
  const preds: string[] = []
  const params: unknown[] = []
  if (status) {
    params.push(status)
    preds.push(`r.status = $${params.length}`)
  }
  if (docId) {
    params.push(docId)
    preds.push(
      `(r.document_id = $${params.length} OR r.related_document_id = $${params.length})`,
    )
  }
  const where = preds.length ? ` WHERE ${preds.join(' AND ')}` : ''
  const rows = await AppDataSource.query(
    `${SELECT}${where} ORDER BY r.created_at DESC, r.id DESC`,
    params,
  )
  return rows.map(toRow)
}

/** Transaction-local helpers shared by review, unlink, and manual
 * create/revive. All reads and writes for one mutation go through the same
 * transaction's manager so the state change and its audit commit together. */
async function getRaw(
  manager: EntityManager,
  id: string,
  lock: boolean,
): Promise<RelationSnapshot | null> {
  // Lock the relation row alone, before any state validation, so a concurrent
  // mutation serializes against the locked, current state.
  const rows = await manager.query(
    `${SNAPSHOT_SELECT} WHERE id = $1${lock ? ' FOR UPDATE' : ''}`,
    [id],
  )
  return rows[0] ? toSnapshot(rows[0]) : null
}

async function getRelation(
  manager: EntityManager,
  id: string,
): Promise<RelationRow | null> {
  const rows = await manager.query(`${SELECT} WHERE r.id = $1`, [id])
  return rows.length ? toRow(rows[0]) : null
}

/** Valid transitions. Flip is valid in every supported status and preserves
 * status; confirm restores rejected rows; reject and unlink apply only to
 * their stated starting states. */
function canTransition(
  status: string,
  action: 'confirm' | 'reject' | 'flip' | 'unlink',
): boolean {
  if (action === 'flip') return true
  if (action === 'confirm') return status !== 'confirmed'
  if (action === 'reject') return status === 'suggested'
  return status === 'confirmed' // unlink
}

async function applyTransition(
  id: string,
  action: 'confirm' | 'reject' | 'flip' | 'unlink',
  reviewer: string,
): Promise<ReviewResult> {
  try {
    return await AppDataSource.transaction(async (manager) => {
      const before = await getRaw(manager, id, true)
      if (!before) return null
      if (!canTransition(before.status, action)) {
        return { conflict: true, reason: 'invalid_state' as const }
      }
      if (action === 'flip') {
        await manager.query(
          `UPDATE document_relations
              SET document_id = related_document_id, related_document_id = document_id,
                  reviewed_by = $2, reviewed_at = now()
            WHERE id = $1`,
          [id, reviewer],
        )
      } else {
        const target = action === 'confirm' ? 'confirmed' : 'rejected' // reject and unlink
        await manager.query(
          `UPDATE document_relations
              SET status = $2, reviewed_by = $3, reviewed_at = now()
            WHERE id = $1`,
          [id, target, reviewer],
        )
      }
      const after = await getRaw(manager, id, false)
      if (!after) return null
      await audit(manager, id, reviewer, before, after)
      return await getRelation(manager, id)
    })
  } catch (err) {
    // Classify outside the transaction callback: PostgreSQL has already rolled
    // back, so a typed unique-index conflict can be returned safely. Audit and
    // unknown errors rethrow — the mutation must not survive a failed audit.
    const reason = classifyConflict(err)
    if (reason) return { conflict: true, reason }
    throw err
  }
}

export async function reviewRelation(
  id: string,
  action: 'confirm' | 'reject' | 'flip',
  reviewer: string,
): Promise<ReviewResult> {
  return applyTransition(id, action, reviewer)
}

export async function unlinkRelation(
  id: string,
  reviewer: string,
): Promise<ReviewResult> {
  return applyTransition(id, 'unlink', reviewer)
}

export async function createManualRelation(
  translationDocId: string,
  originalDocId: string,
  reviewer: string,
): Promise<ManualResult> {
  let id: string
  let before: RelationSnapshot | Record<string, never> = {}
  try {
    const r = await AppDataSource.query(
      `INSERT INTO document_relations
         (document_id, related_document_id, source, status, reviewed_by, reviewed_at)
       VALUES ($1, $2, 'human', 'confirmed', $3, now())
       RETURNING id`,
      [translationDocId, originalDocId, reviewer],
    )
    id = r[0].id
  } catch (err) {
    const reason = classifyConflict(err)
    if (reason !== 'pair_exists') {
      if (reason) return { conflict: true, reason }
      throw err
    }
    // The pair already has a row. A rejected row (an unlink is a soft delete)
    // is invisible in every queue view, so re-adding the pair must revive it
    // in the orientation the admin now chooses — not dead-end them with a 409.
    // Suggested rows stay a conflict: the queue can actually review those.
    const rows = await AppDataSource.query(
      `${SNAPSHOT_SELECT}
        WHERE relation_type = 'translation_of'
          AND LEAST(document_id::text, related_document_id::text) = LEAST($1::text, $2::text)
          AND GREATEST(document_id::text, related_document_id::text) = GREATEST($1::text, $2::text)`,
      [translationDocId, originalDocId],
    )
    const existing = rows[0] ? toSnapshot(rows[0]) : null
    if (!existing || existing.status !== 'rejected')
      return { conflict: true, reason: 'pair_exists' }
    try {
      const result = await AppDataSource.query(
        `UPDATE document_relations
            SET document_id = $2, related_document_id = $3, source = 'human',
                status = 'confirmed', reviewed_by = $4, reviewed_at = now()
          WHERE id = $1 AND status = 'rejected'
          RETURNING id`,
        [existing.id, translationDocId, originalDocId, reviewer],
      )
      // TypeORM returns [rows, rowCount] for UPDATE RETURNING, flat rows for INSERT.
      const updatedRows = Array.isArray(result[0]) ? result[0] : result
      if (!updatedRows.length) return { conflict: true, reason: 'pair_exists' }
      id = existing.id
      before = existing
    } catch (err2) {
      const reason2 = classifyConflict(err2)
      if (reason2) return { conflict: true, reason: reason2 }
      throw err2
    }
  }
  const after = toSnapshot(
    (await AppDataSource.query(`${SNAPSHOT_SELECT} WHERE id = $1`, [id]))[0],
  )
  await AppDataSource.transaction(async (m) =>
    audit(m, id, reviewer, before, after),
  )
  const result = await getRelation(AppDataSource.manager, id)
  if (!result) throw new Error('relation row vanished after audit')
  return result
}
