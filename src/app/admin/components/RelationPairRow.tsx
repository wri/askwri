'use client'

import type React from 'react'
import type { RelationRow } from '@/db/queries/documentRelations'
import { actionButton } from '../lib/buttonStyles'
import { StatusChip } from './StatusChip'

export type RelationAction = 'confirm' | 'reject' | 'flip' | 'unlink'

const SignalChips = ({ signals }: { signals: Record<string, unknown> }) => {
  const parts: string[] = []
  if (typeof signals.title_similarity === 'number')
    parts.push(`title ${signals.title_similarity}`)
  if (typeof signals.embedding_similarity === 'number')
    parts.push(`embed ${signals.embedding_similarity}`)
  if (
    Array.isArray(signals.language_disagreement) &&
    signals.language_disagreement.length
  )
    parts.push('language mismatch')
  if (parts.length === 0) return null
  return <span>{parts.join(' · ')}</span>
}

const DocLine = ({
  label,
  summary,
  docId,
  current,
}: {
  label: string
  summary: { externalId: string; title: string | null; language: string | null }
  docId: string
  current: boolean
}) => (
  <div>
    <span>{label}</span> <span>[{summary.language ?? '?'}]</span>{' '}
    <a href={`/admin/documents/${docId}`}>
      {summary.title ?? summary.externalId}
    </a>{' '}
    <span>({summary.externalId})</span>
    {current && <span> — this document</span>}
  </div>
)

function utcParts(iso: string | null): { text: string; iso: string } | null {
  if (!iso) return null
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return null
  const normalized = d.toISOString()
  return {
    text: normalized.slice(0, 16).replace('T', ' ') + ' UTC',
    iso: normalized,
  }
}

/**
 * RelationPairRow — one translation-pair relation, all statuses, with the
 * full applicable action set (issue #325). Suggested: Confirm pair / Not a
 * pair. Confirmed: Unlink. Rejected: Restore pair. Every status can flip
 * direction; flip preserves status.
 */
export const RelationPairRow = ({
  relation,
  docId,
  disabled,
  onAction,
}: {
  relation: RelationRow
  docId?: string
  disabled: boolean
  onAction: (id: string, action: RelationAction) => void
}): React.JSX.Element => {
  const button = (action: RelationAction, label: string) => (
    <button
      type='button'
      className='admin-btn'
      style={actionButton}
      disabled={disabled}
      onClick={() => onAction(relation.id, action)}
    >
      {label}
    </button>
  )

  const reviewedIso = utcParts(relation.reviewedAt)

  return (
    <section
      aria-label={'Relation ' + relation.id}
      style={{ border: '1px solid #eee', padding: 8, marginBottom: 8 }}
    >
      <div style={{ marginBottom: 4 }}>
        <StatusChip status={relation.status} />
      </div>
      {/* original (related_document_id) on top; the original always wins */}
      <DocLine
        label='Original:'
        summary={relation.original}
        docId={relation.relatedDocumentId}
        current={relation.relatedDocumentId === docId}
      />
      <DocLine
        label='Translation:'
        summary={relation.translation}
        docId={relation.documentId}
        current={relation.documentId === docId}
      />
      {relation.status === 'rejected' && (
        <>
          <div>
            Inactive. This pair will not be suggested again automatically.
          </div>
          <div>Restore confirms the pair in the direction shown above.</div>
        </>
      )}
      {relation.signals && Object.keys(relation.signals).length > 0 && (
        <div style={{ color: '#595959', fontSize: 13 }}>
          signals: <SignalChips signals={relation.signals} />
        </div>
      )}
      <div style={{ margin: '4px 0' }}>
        <button
          type='button'
          className='admin-btn'
          style={actionButton}
          disabled={disabled}
          onClick={() => onAction(relation.id, 'flip')}
        >
          Flip direction
        </button>{' '}
        {relation.status === 'suggested' && (
          <>
            {button('confirm', 'Confirm pair')} {button('reject', 'Not a pair')}
          </>
        )}
        {relation.status === 'confirmed' && button('unlink', 'Unlink')}
        {relation.status === 'rejected' && button('confirm', 'Restore pair')}
      </div>
      <div style={{ color: '#595959', fontSize: 13 }}>
        Source: {relation.source}
        {relation.confidence != null
          ? ` · confidence ${relation.confidence}`
          : ''}
      </div>
      {(relation.reviewedBy || reviewedIso) && (
        <div style={{ color: '#595959', fontSize: 13 }}>
          {relation.reviewedBy
            ? `Reviewed by ${relation.reviewedBy}`
            : 'Reviewed at'}
          {reviewedIso && (
            <>
              {' '}
              {relation.reviewedBy ? 'at ' : ''}
              <time dateTime={reviewedIso.iso}>{reviewedIso.text}</time>
            </>
          )}
        </div>
      )}
    </section>
  )
}

export default RelationPairRow
