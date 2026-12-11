'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { Box, Heading, Text } from '@chakra-ui/react'
import { adminFetch, AdminApiError } from '../lib/api'
import { actionButton } from '../lib/buttonStyles'
import { Flash } from './Flash'
import { RelationPairRow } from './RelationPairRow'
import type { RelationAction } from './RelationPairRow'
import type { RelationRow } from '@/db/queries/documentRelations'

const ORPHAN_NOTE =
  'Withdrawing this document also removes its linked translation from results (the pair is one work).'

const REFRESH_FAILED_MESSAGE = 'Relations could not be refreshed.'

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
 * All writes (row actions and manual links) serialize through one synchronous
 * gate that spans the mutation AND its reload. Loads are generation-guarded
 * and aborted: a late response for a previous document can never overwrite
 * the current panel. A committed mutation whose reload failed keeps the
 * returned state on screen and disables writes until Retry succeeds.
 */
export const RelationsPanel = ({ docId }: { docId?: string } = {}) => {
  const [relations, setRelations] = useState<RelationRow[]>([])
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading')
  const [refreshFailed, setRefreshFailed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [linkExt, setLinkExt] = useState('')
  const [linkMode, setLinkMode] = useState<'translation' | 'original'>(
    'translation',
  )

  const loadGenRef = useRef(0)
  const scopeRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)
  const busyRef = useRef(false)

  type LoadOutcome =
    { kind: 'ok'; rows: RelationRow[] } | { kind: 'stale' } | { kind: 'error' }

  const runLoad = useCallback(async (): Promise<LoadOutcome> => {
    const gen = ++loadGenRef.current
    const scope = scopeRef.current
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    try {
      let loaded: RelationRow[]
      if (docId) {
        const body = await adminFetch<{ relations: RelationRow[] }>(
          `/api/admin/relations?docId=${encodeURIComponent(docId)}`,
          { signal: controller.signal },
        )
        loaded = body.relations ?? []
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
        loaded = [
          ...(suggested.relations ?? []),
          ...(confirmed.relations ?? []),
        ]
      }
      // A late response for an abandoned generation or a previous document
      // must never overwrite the current panel.
      if (gen !== loadGenRef.current || scopeRef.current !== scope)
        return { kind: 'stale' }
      return { kind: 'ok', rows: loaded }
    } catch (err: any) {
      if (gen !== loadGenRef.current || scopeRef.current !== scope)
        return { kind: 'stale' }
      if (err?.name === 'AbortError') return { kind: 'stale' }
      return { kind: 'error' }
    }
  }, [docId])

  /** Initial load and its Retry: loading/error phases replace the body. */
  const initialLoad = useCallback(async () => {
    const scope = scopeRef.current
    setPhase('loading')
    const out = await runLoad()
    if (scopeRef.current !== scope || out.kind === 'stale') return
    if (out.kind === 'error') {
      setPhase('error')
      return
    }
    setRelations(out.rows)
    setPhase('ready')
    setRefreshFailed(false)
  }, [runLoad])

  /** Post-mutation reload: keeps displayed rows and notices; reports whether
   * the refresh succeeded so the caller can distinguish a committed mutation
   * from a refresh failure. */
  const refresh = useCallback(async (): Promise<boolean> => {
    const scope = scopeRef.current
    const out = await runLoad()
    if (scopeRef.current !== scope || out.kind !== 'ok') return false
    setRelations(out.rows)
    setPhase('ready')
    setRefreshFailed(false)
    return true
  }, [runLoad])

  useEffect(() => {
    // Navigation resets everything: rows, notices, errors, and the manual
    // form belong to the previous document's scope.
    const scope = ++scopeRef.current
    busyRef.current = false
    // eslint-disable-next-line react-hooks/set-state-in-effect -- navigation reset
    setBusy(false)
    setRefreshFailed(false)
    setLinkMode('translation')
    setRelations([])
    setNotice(null)
    setError(null)
    setLinkExt('')
    initialLoad()
    return () => {
      // Invalidate work even if fetch ignores abort, and distinguish A → B → A.
      scopeRef.current = scope + 1
      abortRef.current?.abort()
    }
  }, [initialLoad])

  /** Insert or replace one row by id, preserving createdAt DESC, id DESC
   * order. The global queue drops returned rejected rows. */
  const upsertReturned = (row: RelationRow) => {
    setRelations((prev) => {
      if (!docId && row.status === 'rejected') {
        return prev.filter((r) => r.id !== row.id)
      }
      const next =
        prev.findIndex((r) => r.id === row.id) >= 0
          ? prev.map((r) => (r.id === row.id ? row : r))
          : [...prev, row]
      return [...next].sort((a, b) => {
        if (a.createdAt !== b.createdAt)
          return a.createdAt < b.createdAt ? 1 : -1
        return a.id < b.id ? 1 : -1
      })
    })
  }

  const successNotice = (action: RelationAction, priorStatus?: string) => {
    if (action === 'confirm') {
      return priorStatus === 'rejected' ? 'Pair restored.' : 'Pair confirmed.'
    }
    if (action === 'reject') return 'Marked not a pair.'
    if (action === 'flip') return 'Direction flipped.'
    return 'Unlinked.'
  }

  const act = async (id: string, action: RelationAction) => {
    const scope = scopeRef.current
    // Synchronous gate: protects even before React can rerender.
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setNotice(null)
    setError(null)
    try {
      const body = await adminFetch<{ relation: RelationRow }>(
        `/api/admin/relations/${id}`,
        {
          method: 'PATCH',
          body: JSON.stringify({ action }),
        },
      )
      if (scopeRef.current !== scope) return
      const prior = relations.find((r) => r.id === id)
      upsertReturned(body.relation)
      setNotice(successNotice(action, prior?.status))
      const ok = await refresh()
      if (scopeRef.current !== scope) return
      if (!ok) setRefreshFailed(true)
    } catch (err) {
      if (scopeRef.current !== scope) return
      if (err instanceof AdminApiError && err.status === 409) {
        // A concurrent change won: show the server's message and refresh so
        // the conflicting row is visible. Never infer conflicts from text.
        setError(err.message)
        const ok = await refresh()
        if (!ok && scopeRef.current === scope) setRefreshFailed(true)
      } else {
        setError(err instanceof Error ? err.message : String(err))
      }
    } finally {
      if (scopeRef.current === scope) {
        busyRef.current = false
        setBusy(false)
      }
    }
  }

  const submitLink = async () => {
    const scope = scopeRef.current
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setNotice(null)
    setError(null)
    const ext = linkExt.trim()
    try {
      if (!ext) {
        setError('Enter an external id.')
        return
      }
      if (!docId) return
      const body = await adminFetch<{
        items: { id: string; externalId: string }[]
      }>(`/api/admin/documents?search=${encodeURIComponent(ext)}&limit=500`)
      if (scopeRef.current !== scope) return
      const match = body.items.find((i) => i.externalId === ext)
      if (!match) {
        setError(`No document with external id "${ext}".`)
        return
      }
      if (match.id === docId) {
        setError('A document cannot be linked to itself.')
        return
      }
      const translationDocId = linkMode === 'translation' ? docId : match.id
      const originalDocId = linkMode === 'translation' ? match.id : docId
      const created = await adminFetch<{ relation: RelationRow }>(
        '/api/admin/relations',
        {
          method: 'POST',
          body: JSON.stringify({ translationDocId, originalDocId }),
        },
      )
      if (scopeRef.current !== scope) return
      upsertReturned(created.relation)
      setNotice('Linked.')
      // Clear only on committed POST success — even if the reload fails.
      setLinkExt('')
      const ok = await refresh()
      if (scopeRef.current !== scope) return
      if (!ok) setRefreshFailed(true)
    } catch (err) {
      if (scopeRef.current !== scope) return
      // Failures keep the entered input.
      if (err instanceof AdminApiError && err.status === 409) {
        setError(err.message)
        const ok = await refresh()
        if (!ok && scopeRef.current === scope) setRefreshFailed(true)
      } else {
        setError(err instanceof Error ? err.message : String(err))
      }
    } finally {
      if (scopeRef.current === scope) {
        busyRef.current = false
        setBusy(false)
      }
    }
  }

  // Retry a refresh without hiding the last committed state or success notice.
  const retryRefresh = async () => {
    if (busyRef.current) return
    const scope = scopeRef.current
    busyRef.current = true
    setBusy(true)
    try {
      const ok = await refresh()
      if (scopeRef.current === scope && !ok) setRefreshFailed(true)
    } finally {
      if (scopeRef.current === scope) {
        busyRef.current = false
        setBusy(false)
      }
    }
  }

  const isOriginalOfConfirmed = docId
    ? relations.some(
        (r) => r.status === 'confirmed' && r.relatedDocumentId === docId,
      )
    : false

  const writesDisabled = busy || refreshFailed || phase !== 'ready'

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
              initialLoad()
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
            disabled={writesDisabled}
            onAction={act}
          />
        ))}
      {refreshFailed && phase === 'ready' && (
        <div>
          <Text style={{ color: '#555' }}>{REFRESH_FAILED_MESSAGE}</Text>
          <button
            type='button'
            className='admin-btn'
            style={actionButton}
            disabled={busy}
            onClick={retryRefresh}
          >
            Retry
          </button>
        </div>
      )}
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
            disabled={writesDisabled}
            style={{ padding: '4px 8px', marginRight: 8 }}
          />
          <label style={{ marginRight: 8 }}>
            <input
              type='radio'
              name='linkmode'
              checked={linkMode === 'translation'}
              disabled={writesDisabled}
              onChange={() => setLinkMode('translation')}
            />{' '}
            This document is the translation; counterpart is the original
          </label>
          <label style={{ marginRight: 8 }}>
            <input
              type='radio'
              name='linkmode'
              checked={linkMode === 'original'}
              disabled={writesDisabled}
              onChange={() => setLinkMode('original')}
            />{' '}
            This document is the original; counterpart is the translation
          </label>
          <button
            type='button'
            className='admin-btn'
            style={actionButton}
            disabled={writesDisabled}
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
