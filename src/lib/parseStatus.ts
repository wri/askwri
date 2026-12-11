/**
 * Wording for the nightly parse batch (docs/superpowers/specs/
 * 2026-12-10-large-doc-nightly-batch-parse-design.md, section 7).
 */
export const NIGHTLY_NOTE =
  'New documents are parsed in the nightly batch (midnight US Eastern) at half the cost. Please check back in the morning. Use Parse now only if you need the document today.'

// Shown after a re-ingest, where NIGHTLY_NOTE's "new documents" framing is wrong.
export const REINGEST_NOTE =
  'Re-queued. A changed PDF waits for the nightly batch (midnight US Eastern); an unchanged one re-uses its stored text and runs at once.'

// "Re-ingest now" that switched an already-open job: pages it already put in
// tonight's batch are not re-sent, so part of the document still waits.
export const REINGEST_SWITCHED_NOTE =
  "Re-queued. Pages already in tonight's batch come back at the normal time; the rest parse now."

export interface ParseState {
  job: { status: string; parseMode?: string; awaitingBatch?: boolean } | null
  pendingPages: number
  submittedPages: number
}

export function parseStatusLine(s: ParseState): string | null {
  if (
    !s.job ||
    !['queued', 'running'].includes(s.job.status) ||
    !s.job.awaitingBatch
  )
    return null
  if (s.submittedPages > 0)
    return `In tonight's parse batch (${s.submittedPages} pages); expected by morning.`
  return `Waiting for tonight's parse batch (${s.pendingPages} pages), sent at midnight US Eastern.`
}
