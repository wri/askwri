/**
 * Metadata judge — shared shapes and display helpers for the admin UI.
 * Rows come from metadata_judgments (written by the Python worker,
 * search-service/worker/stages/judge.py).
 */

export interface JudgeFieldVerdict {
  value?: unknown
  p?: number
  skipped?: string
}
export type JudgeFields = Record<string, JudgeFieldVerdict>

export interface LatestJudgment {
  score: number | null
  threshold: number
  promoted: boolean
  error: string | null
  fields: JudgeFields
  model?: string
  createdAt?: string
}

/** Column name -> label, in extraction order. */
export const FIELD_LABEL: Record<string, string> = {
  title: 'Title',
  title_en: 'English title',
  authors: 'Authors',
  doi: 'DOI',
  year_published: 'Year',
  article_type: 'Type',
  wri_primary_office: 'Office',
}

export function weakestField(
  fields: JudgeFields | null | undefined,
): { field: string; p: number } | null {
  let weakest: { field: string; p: number } | null = null
  for (const [field, verdict] of Object.entries(fields ?? {})) {
    if (typeof verdict?.p !== 'number') continue
    if (!weakest || verdict.p < weakest.p) weakest = { field, p: verdict.p }
  }
  return weakest
}

/** One line for the review queue's "Why flagged" column; null = nothing to say. */
export function judgeReason(
  j: LatestJudgment | null | undefined,
): string | null {
  if (!j) return null
  if (j.error) return `Judge: no verdict (${j.error.slice(0, 80)})`
  const w = weakestField(j.fields)
  if (!w) return null
  const label = FIELD_LABEL[w.field] ?? w.field
  if (j.score != null && j.score >= j.threshold) {
    return `Judge: passed (weakest ${label} p=${w.p.toFixed(2)}) but was not auto-promoted`
  }
  return `Judge: ${label} p=${w.p.toFixed(2)} (threshold ${j.threshold.toFixed(2)})`
}
