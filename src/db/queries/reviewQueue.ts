import { AppDataSource } from '../data-source'
import type { LatestJudgment } from '@/lib/judge'

export interface ReviewQueueItem {
  id: string
  externalId: string
  title: string | null
  language: string | null
  status: string
  extractionConfidence: number | null
  jobStatus: string | null
  jobError: string | null
  jobAttempts: number | null
  suggestedTagCount: number
  createdAt: string
  judge: LatestJudgment | null
}

export interface JudgePromotedItem {
  id: string
  externalId: string
  title: string | null
  language: string | null
  judge: LatestJudgment | null
  promotedAt: string | null
}

/** Latest metadata_judgments row per document, as `mj`. */
const LATEST_JUDGMENT = `
    LEFT JOIN LATERAL (
      SELECT score::float AS score, threshold::float AS threshold, promoted,
             error, fields, model, created_at
      FROM metadata_judgments
      WHERE document_id = d.id
      ORDER BY created_at DESC
      LIMIT 1
    ) mj ON true`

const JUDGE_OBJECT = `
    CASE WHEN mj.created_at IS NULL THEN NULL ELSE json_build_object(
      'score', mj.score, 'threshold', mj.threshold, 'promoted', mj.promoted,
      'error', mj.error, 'fields', mj.fields, 'model', mj.model,
      'createdAt', mj.created_at) END`

/**
 * Documents needing human attention: status needs_review/error, or whose
 * latest ingestion job errored out (job exhausted retries while the document
 * may still sit in draft/processing). Each row carries the latest judge
 * verdict, if any.
 */
export async function getReviewQueue(): Promise<ReviewQueueItem[]> {
  return AppDataSource.query(`
    SELECT d.id,
           d.external_id            AS "externalId",
           d.title,
           d.language,
           d.status,
           d.extraction_confidence::float AS "extractionConfidence",
           j.status                 AS "jobStatus",
           j.error                  AS "jobError",
           j.attempts               AS "jobAttempts",
           COALESCE(st.n, 0)        AS "suggestedTagCount",
           d.created_at             AS "createdAt",
           ${JUDGE_OBJECT}          AS judge
    FROM documents d
    LEFT JOIN LATERAL (
      SELECT status, error, attempts
      FROM ingestion_jobs
      WHERE document_id = d.id
      ORDER BY created_at DESC
      LIMIT 1
    ) j ON true
    LEFT JOIN LATERAL (
      SELECT count(*)::int AS n
      FROM document_tags dt
      WHERE dt.document_id = d.id AND dt.status = 'suggested'
    ) st ON true
    ${LATEST_JUDGMENT}
    WHERE d.status IN ('needs_review', 'error')
       OR j.status = 'error'
    ORDER BY d.created_at DESC
  `)
}

/**
 * Judge-promoted documents no person has checked yet (verified_by='judge'),
 * weakest score first: the narrowest passes are where a spot-check pays off.
 */
export async function getJudgePromoted(): Promise<JudgePromotedItem[]> {
  return AppDataSource.query(`
    SELECT d.id,
           d.external_id   AS "externalId",
           d.title,
           d.language,
           ${JUDGE_OBJECT} AS judge,
           p.created_at    AS "promotedAt"
    FROM documents d
    ${LATEST_JUDGMENT}
    LEFT JOIN LATERAL (
      SELECT created_at FROM metadata_judgments
      WHERE document_id = d.id AND promoted
      ORDER BY created_at DESC
      LIMIT 1
    ) p ON true
    WHERE d.status = 'searchable' AND d.verified_by = 'judge'
    ORDER BY mj.score ASC NULLS FIRST, d.created_at DESC
  `)
}
