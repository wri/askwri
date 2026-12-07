'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { Box, Heading, Text } from '@chakra-ui/react'
import { adminFetch } from '../lib/api'
import { actionButton } from '../lib/buttonStyles'
import { Flash } from './Flash'
import { RelationPairRow } from './RelationPairRow'
import type { RelationAction } from './RelationPairRow'
import type { RelationRow } from '@/db/queries/documentRelations'

const ORPHAN_NOTE =
  'Withdrawing this document also removes its linked translation from results (the pair is one work).'

/**
 * RelationsPanel — translation-pair review surface (issue #325).
 *
 * - With `docId` (document page): one all-status GET for that document —
 *   suggested, confirmed, and rejected rows in both endpoint positions —
 *   plus a manual-link form and the orphan warning when the doc is the
 *   original of a confirmed edge. No row is ever hidden by its status.
 * - Without `docId` (review queue): the existing suggested + confirmed lists.
 *   Rejected history and the manual form stay out of the global queue.
 *
 * Loads are generation-guarded and aborted: a late response for a previous
 * document can never overwrite the current panel. Only confirmed edges
 * affect retrieval; the flag (`translation_pairs_enabled`) is OFF by default.
 */
export const RelationsPanel = ({ docId }: { docId?: string } = {}) => {
  const [relations, setRelations] = useState<RelationRow[]>([])
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading')
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [linkExt, setLinkExt] = useState('')
  const [linkMode, setLinkMode] = useState<'translation' | 'original'>(
    'translation',
  )

  const loadGenRef = useRef(0)
  const scopeRef = useRef<string | undefined>(undefined)
  const abortRef = useRef<AbortController | null>(null)

  const load = useCallback(async (): Promise<boolean> => {
    const gen = ++loadGenRef.current
    const scope = docId
    scopeRef.current = scope
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setPhase('loading')
    setNotice(null)
    setError(null)
    try {
      let loaded: RelationRow[]
      if (scope) {
        const body = await adminFetch<{ relations: RelationRow[] }>(
          `/api/admin/relations?docId=${encodeURIComponent(scope)}`,
          { signal: controller.signal },
        )
        loaded = body.relations
      } else {
        const [suggested, confirmed] = await Promise.all([
          adminFetch<{ relations: RelationRow[] }>(
            '/api/admin/relations?status=suggested',
            { signal: controller.signal },
          ),
          adminFetch<{ relations: RelationRow[] }>(
            '/api/admin/relations?status=confirmed',
            { signal: controller.signal },
          ),
        ])
        loaded = [...suggested.relations, ...confirmed.relations]
      }
      // A late response for an abandoned generation or a previous document
      // must never overwrite the current panel.
      if (gen !== loadGenRef.current || scopeRef.current !== scope) return false
      setRelations(loaded)
      setPhase('ready')
      return true
    } catch (err: any) {
      if (gen !== loadGenRef.current || scopeRef.current !== scope) return false
      if (err?.name === 'AbortError') return false
      setPhase('error')
      return false
    }
  }, [docId])

  useEffect(() => {
    // Navigation resets everything: rows, notices, errors, and the manual
    // form belong to the previous document's scope.
    // eslint-disable-next-line react-hooks/set-state-in-effect -- navigation reset
    setRelations([])
    setNotice(null)
    setError(null)
    setLinkExt('')
    load()
    return () => {
      abortRef.current?.abort()
    }
  }, [load])

  const act = async (id: string, action: RelationAction) => {
    const scope = docId
    setBusyId(id)
    setNotice(null)
    setError(null)
    try {
      await adminFetch(`/api/admin/relations/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ action }),
      })
      if (scopeRef.current !== scope) return
      setNotice(
        action === 'confirm'
          ? 'Pair confirmed.'
          : action === 'reject'
            ? 'Marked not a pair.'
            : action === 'flip'
              ? 'Direction flipped.'
              : 'Unlinked.',
      )
      await load()
    } catch (err: any) {
      if (scopeRef.current !== scope) return
      setError(err.message)
    } finally {
      setBusyId(null)
    }
  }

  const submitLink = async () => {
    const scope = docId
    setNotice(null)
    setError(null)
    const ext = linkExt.trim()
    if (!ext) {
      setError('Enter an external id.')
      return
    }
    if (!scope) return
    try {
      const body = await adminFetch<{
        items: { id: string; externalId: string }[]
      }>(`/api/admin/documents?search=${encodeURIComponent(ext)}&limit=500`)
      if (scopeRef.current !== scope) return
      const match = body.items.find((i) => i.externalId === ext)
      if (!match) {
        setError(`No document with external id "${ext}".`)
        return
      }
      const counterpartId = match.id
      const translationDocId =
        linkMode === 'translation' ? scope : counterpartId
      const originalDocId = linkMode === 'translation' ? counterpartId : scope
      await adminFetch('/api/admin/relations', {
        method: 'POST',
        body: JSON.stringify({ translationDocId, originalDocId }),
      })
      if (scopeRef.current !== scope) return
      setNotice('Linked.')
      setLinkExt('')
      await load()
    } catch (err: any) {
      if (scopeRef.current !== scope) return
      setError(err.message)
    }
  }

  const isOriginalOfConfirmed = docId
    ? relations.some(
        (r) => r.status === 'confirmed' && r.relatedDocumentId === docId,
      )
    : false

  const formReady = phase === 'ready'

  return (
    <Box>
      <Heading size='xs' style={{ marginBottom: 4 }}>
        Relations
      </Heading>
      {docId && isOriginalOfConfirmed && (
        <Text style={{ color: '#8a5a15', marginBottom: 8 }}>{ORPHAN_NOTE}</Text>
      )}
      {phase === 'loading' && (
        <Text style={{ color: '#555' }}>Loading relations…</Text>
      )}
      {phase === 'error' && (
        <div>
          <Text style={{ color: '#555' }}>Could not load relations.</Text>
          <button
            type='button'
            className='admin-btn'
            style={actionButton}
            onClick={() => {
              load()
            }}
          >
            Retry
          </button>
        </div>
      )}
      {phase === 'ready' && relations.length === 0 && (
        <Text style={{ color: '#555' }}>
          {docId
            ? 'No translation-pair relations for this document.'
            : 'No translation-pair suggestions.'}
        </Text>
      )}
      {phase === 'ready' &&
        relations.map((r) => (
          <RelationPairRow
            key={r.id}
            relation={r}
            docId={docId}
            disabled={busyId === r.id}
            onAction={act}
          />
        ))}
      {docId && (
        <Box style={{ marginTop: 12 }}>
          <Heading size='xs' style={{ marginBottom: 4 }}>
            Link a translation pair manually
          </Heading>
          <input
            type='text'
            aria-label='counterpart external id'
            placeholder='counterpart external id'
            value={linkExt}
            onChange={(e) => setLinkExt(e.target.value)}
            disabled={!formReady}
            style={{ padding: '4px 8px', marginRight: 8 }}
          />
          <label style={{ marginRight: 8 }}>
            <input
              type='radio'
              name='linkmode'
              checked={linkMode === 'translation'}
              disabled={!formReady}
              onChange={() => setLinkMode('translation')}
            />{' '}
            Link as translation of this document
          </label>
          <label style={{ marginRight: 8 }}>
            <input
              type='radio'
              name='linkmode'
              checked={linkMode === 'original'}
              disabled={!formReady}
              onChange={() => setLinkMode('original')}
            />{' '}
            Link as original of this document
          </label>
          <button
            type='button'
            className='admin-btn'
            style={actionButton}
            disabled={!formReady}
            onClick={submitLink}
          >
            Link
          </button>
        </Box>
      )}
      <Flash
        notice={notice}
        error={error}
        onDismiss={() => {
          setNotice(null)
          setError(null)
        }}
      />
    </Box>
  )
}

export default RelationsPanel
