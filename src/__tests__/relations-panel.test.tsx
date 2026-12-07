import {
  render,
  screen,
  within,
  waitFor,
  fireEvent,
  act,
} from '@testing-library/react'
import '@testing-library/jest-dom'
import RelationsPanel from '@/app/admin/components/RelationsPanel'
import ChakraProvider from '@/app/Providers/ChakraProvider'

jest.mock('next/navigation', () => ({
  useParams: () => ({}),
  useRouter: () => ({
    push: jest.fn(),
    replace: jest.fn(),
    refresh: jest.fn(),
  }),
  usePathname: () => '/admin/review',
  useSearchParams: () => ({ get: () => null }),
}))

interface DocInfo {
  id: string
  externalId: string
  title: string | null
  language: string | null
}

const doc = (
  id: string,
  externalId: string,
  title: string | null,
  language: string | null,
): DocInfo => ({ id, externalId, title, language })

const docT = doc('doc-t', 'ext_t', 'Translation Title', 'en')
const docO = doc('doc-o', 'ext_o', 'Original Title', 'zh')
const docO2 = doc('doc-o2', 'ext_o2', 'Other Original', 'es')
const docT2 = doc('doc-t2', 'ext_t2', 'Other English', 'en')
const docO3 = doc('doc-o3', 'ext_o3', 'Third Original', 'de')
const docX = doc('doc-x', 'ext_x', 'Unrelated X', 'fr')
const docY = doc('doc-y', 'ext_y', 'Unrelated Y', 'pt')

let seq = 0

interface Gate {
  promise: Promise<any>
  resolve: (value?: any) => void
  reject: (reason?: unknown) => void
}

function defer(): Gate {
  let resolve!: Gate['resolve']
  let reject!: Gate['reject']
  const promise = new Promise<any>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** Stateful in-memory admin server: routes relation GET/POST/PATCH and the
 * external-id document lookup, keeping summaries derived from the docs map so
 * mutations update stored endpoints AND summaries. */
function createServer(initialRows: Record<string, unknown>[] = []) {
  const docs = new Map<string, DocInfo>()
  const rows: Record<string, any>[] = []
  const calls: Array<{ url: string; init: any }> = []
  const gates: Array<{ pattern: string; gate: Gate; used: boolean }> = []
  const failures: Array<{
    pattern: string
    status: number
    error: string
    used: boolean
  }> = []

  const summariesFor = (id: string) => {
    const d = docs.get(id)
    return {
      externalId: d?.externalId ?? id,
      title: d?.title ?? null,
      language: d?.language ?? null,
    }
  }

  const rebuild = (r: Record<string, any>) => ({
    ...r,
    translation: summariesFor(r.documentId),
    original: summariesFor(r.relatedDocumentId),
  })

  /** Seed one relation; summaries are derived from the two doc infos. */
  function mkRow(
    t: DocInfo,
    o: DocInfo,
    status: string,
    extra: Record<string, unknown> = {},
  ) {
    docs.set(t.id, t)
    docs.set(o.id, o)
    const row = {
      id: `rel-${++seq}`,
      documentId: t.id,
      relatedDocumentId: o.id,
      relationType: 'translation_of',
      status,
      source: 'system',
      confidence: 0.98,
      signals: {
        title_similarity: 0.98,
        embedding_similarity: 0.72,
        language_disagreement: [
          { external_id: 'x', stamped: 'zh', detected: 'en' },
        ],
      },
      createdAt: '2026-01-01T00:00:00Z',
      reviewedBy: null,
      reviewedAt: null,
      ...extra,
    }
    rows.push(row)
    return row
  }

  initialRows.forEach(([t, o, status, extra]) =>
    mkRow(t as DocInfo, o as DocInfo, status as string, extra),
  )

  const unorderedMatch = (r: Record<string, any>, a: string, b: string) =>
    (r.documentId === a && r.relatedDocumentId === b) ||
    (r.documentId === b && r.relatedDocumentId === a)

  const res = (status: number, body: unknown) => ({
    ok: status < 400,
    status,
    json: () => Promise.resolve(body),
  })

  async function handle(url: string, init: any) {
    const u = new URL(url, 'http://localhost')
    const method = init?.method ?? 'GET'
    const failure = failures.find(
      (f) => !f.used && url.includes(f.pattern) && f.pattern !== '',
    )
    if (failure) {
      failure.used = true
      return res(failure.status, { ok: false, error: failure.error })
    }
    if (u.pathname === '/api/admin/relations') {
      if (method === 'POST') {
        const body = JSON.parse(init.body)
        const existing = rows.find((r) =>
          unorderedMatch(r, body.translationDocId, body.originalDocId),
        )
        if (existing && existing.status === 'rejected') {
          existing.documentId = body.translationDocId
          existing.relatedDocumentId = body.originalDocId
          existing.status = 'confirmed'
          existing.source = 'human'
          existing.reviewedBy = 'tester'
          existing.reviewedAt = '2026-12-07T12:00:00Z'
          return res(200, { ok: true, relation: rebuild(existing) })
        }
        if (existing) {
          return res(409, { ok: false, error: 'pair conflict' })
        }
        const newRow = {
          id: `rel-${++seq}`,
          documentId: body.translationDocId,
          relatedDocumentId: body.originalDocId,
          relationType: 'translation_of',
          status: 'confirmed',
          source: 'human',
          confidence: null,
          signals: {},
          createdAt: '2026-12-07T12:00:00Z',
          reviewedBy: 'tester',
          reviewedAt: '2026-12-07T12:00:00Z',
        }
        rows.push(newRow)
        return res(200, { ok: true, relation: rebuild(newRow) })
      }
      const docId = u.searchParams.get('docId')
      const status = u.searchParams.get('status')
      let filtered = rows
      if (docId)
        filtered = filtered.filter(
          (r) => r.documentId === docId || r.relatedDocumentId === docId,
        )
      if (status) filtered = filtered.filter((r) => r.status === status)
      return res(200, { ok: true, relations: filtered.map(rebuild) })
    }
    const match = u.pathname.match(/^\/api\/admin\/relations\/([^/]+)$/)
    if (match && method === 'PATCH') {
      const row = rows.find((r) => r.id === match[1])
      if (!row) return res(404, { ok: false, error: 'not found' })
      const action = JSON.parse(init.body).action as string
      const valid: Record<string, string[]> = {
        suggested: ['confirm', 'reject', 'flip'],
        confirmed: ['flip', 'unlink'],
        rejected: ['confirm', 'flip'],
      }
      if (!valid[row.status].includes(action)) {
        return res(409, { ok: false, error: 'stale action' })
      }
      if (action === 'flip') {
        const t = row.documentId
        row.documentId = row.relatedDocumentId
        row.relatedDocumentId = t
      } else if (action === 'unlink') {
        row.status = 'rejected'
      } else {
        row.status = action === 'confirm' ? 'confirmed' : 'rejected'
      }
      row.reviewedBy = 'tester'
      row.reviewedAt = '2026-12-07T12:00:00Z'
      return res(200, { ok: true, relation: rebuild(row) })
    }
    if (u.pathname === '/api/admin/documents') {
      const search = u.searchParams.get('search') ?? ''
      const items = [...docs.values()]
        .filter((d) => d.externalId.includes(search))
        .map((d) => ({ id: d.id, externalId: d.externalId }))
      return res(200, { ok: true, items })
    }
    return res(200, { ok: true })
  }

  const fetchMock = jest.fn((url: string, init?: any) => {
    calls.push({ url, init })
    const g = gates.find((x) => !x.used && url.includes(x.pattern))
    if (g) {
      g.used = true
      return g.gate.promise
    }
    return handle(url, init)
  })
  global.fetch = fetchMock as any

  /** The next request whose URL contains `pattern` waits on the returned gate. */
  function gate(pattern: string): Gate {
    const g = defer()
    gates.push({ pattern, gate: g, used: false })
    return g
  }

  /** The next request matching `pattern` answers with an error body. */
  function failNext(pattern: string, status: number, error: string) {
    failures.push({ pattern, status, error, used: false })
  }

  return {
    fetchMock,
    calls,
    mkRow,
    gate,
    failNext,
    docs,
    rows,
    rebuildRow: rebuild,
  }
}

const region = (id: string) =>
  screen.getByRole('region', { name: `Relation ${id}` })

const renderPanel = (props?: { docId?: string }) =>
  render(
    <ChakraProvider>
      <RelationsPanel {...props} />
    </ChakraProvider>,
  )

const ORPHAN_NOTE =
  'Withdrawing this document also removes its linked translation from results (the pair is one work).'

describe('RelationsPanel (jsdom)', () => {
  it('renders a suggestion row with both titles, languages, and signal chips', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    renderPanel({ docId: 'doc-t' })

    const r = await waitFor(() => region(server.rows[0].id))
    expect(within(r).getByText('Translation Title')).toBeInTheDocument()
    expect(within(r).getByText('Original Title')).toBeInTheDocument()
    expect(within(r).getByText('[en]')).toBeInTheDocument()
    expect(within(r).getByText('[zh]')).toBeInTheDocument()
    expect(within(r).getByText(/title 0\.98/)).toBeInTheDocument()
    expect(within(r).getByText(/embed 0\.72/)).toBeInTheDocument()
    expect(within(r).getByText(/language mismatch/)).toBeInTheDocument()
  })

  it('clicking Confirm PATCHes {action:"confirm"}', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    renderPanel()

    const row = await waitFor(() => region(server.rows[0].id))
    fireEvent.click(within(row).getByRole('button', { name: 'Confirm pair' }))

    await waitFor(() => {
      const patch = server.calls.find(
        (c) =>
          c.url === `/api/admin/relations/${server.rows[0].id}` &&
          c.init?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(patch!.init.body).toBe(JSON.stringify({ action: 'confirm' }))
    })
  })

  it('clicking "Not a pair" PATCHes {action:"reject"}', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    renderPanel()

    const row = await waitFor(() => region(server.rows[0].id))
    fireEvent.click(within(row).getByRole('button', { name: 'Not a pair' }))

    await waitFor(() => {
      const patch = server.calls.find(
        (c) =>
          c.url === `/api/admin/relations/${server.rows[0].id}` &&
          c.init?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(patch!.init.body).toBe(JSON.stringify({ action: 'reject' }))
    })
  })

  it('clicking Flip direction PATCHes {action:"flip"}', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel()

    // Suggested AND confirmed rows both offer the direction switch: a confirmed
    // pair could not be re-oriented before, only unlinked (2026-12-07 dead end).
    await waitFor(() => region(server.rows[1].id))
    const flips = [
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Flip direction',
      }),
      within(region(server.rows[1].id)).getByRole('button', {
        name: 'Flip direction',
      }),
    ]
    fireEvent.click(flips[0]) // the suggested row's flip

    await waitFor(() => {
      const patch = server.calls.find(
        (c) =>
          c.url === `/api/admin/relations/${server.rows[0].id}` &&
          c.init?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(patch!.init.body).toBe(JSON.stringify({ action: 'flip' }))
    })
  })

  it('confirmed row shows Unlink', async () => {
    const server = createServer([
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel()

    const row = await waitFor(() => region(server.rows[0].id))
    expect(
      within(row).getByRole('button', { name: 'Unlink' }),
    ).toBeInTheDocument()
  })

  it('orphan warning renders for originals with a confirmed edge', async () => {
    createServer([
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-o2' }) // doc-o2 is the original of the confirmed row

    await waitFor(() => {
      expect(screen.getByText(ORPHAN_NOTE)).toBeInTheDocument()
    })
  })

  it('orphan warning does not render when the doc is the translation', async () => {
    const server = createServer([
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t2' }) // doc-t2 is the translation

    await waitFor(() => region(server.rows[0].id))
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()
  })

  it('document loads every status once', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docO2,
        docT,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
      [docT, docO3, 'rejected'],
      [docX, docY, 'suggested'],
    ])
    renderPanel({ docId: 'doc-t' })

    await waitFor(() => region(server.rows[0].id))
    const relCalls = server.calls.filter((c) =>
      String(c.url).includes('/api/admin/relations'),
    )
    expect(relCalls).toHaveLength(1)
    const u = new URL(relCalls[0].url, 'http://localhost')
    expect(u.searchParams.get('docId')).toBe('doc-t')
    expect(u.searchParams.has('status')).toBe(false)

    for (const r of server.rows.slice(0, 3)) {
      const row = region(r.id)
      expect(within(row).getByText(r.status)).toBeInTheDocument()
      const hrefs = within(row)
        .getAllByRole('link')
        .map((a) => a.getAttribute('href'))
      expect(hrefs).toContain(`/admin/documents/${r.documentId}`)
      expect(hrefs).toContain(`/admin/documents/${r.relatedDocumentId}`)
      expect(within(row).getByText('Original:')).toBeInTheDocument()
      expect(within(row).getByText('Translation:')).toBeInTheDocument()
      expect(within(row).getAllByText('— this document')).toHaveLength(1)
    }
    expect(within(region(server.rows[0].id)).getByText(/Source: system/))
    expect(within(region(server.rows[1].id)).getByText(/Source: human/))
    expect(within(region(server.rows[0].id)).getByText(/confidence 0\.98/))
    expect(within(region(server.rows[0].id)).getByText(/title 0\.98/))
    expect(within(region(server.rows[0].id)).getByText(/embed 0\.72/))
    expect(within(region(server.rows[0].id)).getByText(/language mismatch/))
    expect(screen.queryByText(/Unrelated/)).not.toBeInTheDocument()
  })

  it('renders nullable summaries and UTC review time', async () => {
    const server = createServer([
      [
        doc('doc-n', 'ext_n', null, null),
        doc('doc-m', 'ext_m', 'Título', 'es'),
        'suggested',
        { reviewedBy: 'tester', reviewedAt: '2026-12-07T10:23:00Z' },
      ],
    ])
    renderPanel({ docId: 'doc-n' })

    const row = await waitFor(() => region(server.rows[0].id))
    expect(within(row).getByText('ext_n')).toBeInTheDocument() // external-id fallback
    expect(within(row).getByText('[?]')).toBeInTheDocument()
    expect(within(row).getByText(/Reviewed by tester at/)).toBeInTheDocument()
    const time = row.querySelector('time')
    expect(time?.getAttribute('datetime')).toBe('2026-12-07T10:23:00.000Z')
    expect(time?.textContent).toBe('2026-12-07 10:23 UTC')
  })

  it('renders nullable summaries with no reviewer or time placeholder', async () => {
    const server = createServer([
      [doc('doc-n', 'ext_n', null, null), docO, 'suggested'],
    ])
    renderPanel({ docId: 'doc-n' })

    const row = await waitFor(() => region(server.rows[0].id))
    expect(row.querySelector('time')).toBeNull()
    expect(row.textContent).not.toContain('Reviewed by')
  })

  it('renders nullable summaries with an invalid review time and no time element', async () => {
    const server = createServer([
      [
        doc('doc-n', 'ext_n', null, null),
        docO,
        'suggested',
        { reviewedBy: 'tester', reviewedAt: 'not-a-date' },
      ],
    ])
    renderPanel({ docId: 'doc-n' })

    const row = await waitFor(() => region(server.rows[0].id))
    expect(row.textContent).not.toContain('Invalid Date')
    expect(row.querySelector('time')).toBeNull()
  })

  it('shows rejected explanations and per-status actions', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docO2,
        docT,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
      [
        docT,
        docO3,
        'rejected',
        { reviewedBy: 'tester', reviewedAt: '2026-12-07T10:00:00Z' },
      ],
    ])
    renderPanel({ docId: 'doc-t' })

    await waitFor(() => region(server.rows[2].id))
    const suggested = region(server.rows[0].id)
    expect(
      within(suggested).getByRole('button', { name: 'Confirm pair' }),
    ).toBeInTheDocument()
    expect(
      within(suggested).getByRole('button', { name: 'Not a pair' }),
    ).toBeInTheDocument()
    expect(
      within(suggested).queryByRole('button', { name: 'Unlink' }),
    ).toBeNull()
    expect(
      within(suggested).queryByRole('button', { name: 'Restore pair' }),
    ).toBeNull()

    const confirmed = region(server.rows[1].id)
    expect(
      within(confirmed).getByRole('button', { name: 'Unlink' }),
    ).toBeInTheDocument()
    expect(
      within(confirmed).queryByRole('button', { name: 'Confirm pair' }),
    ).toBeNull()
    expect(
      within(confirmed).queryByRole('button', { name: 'Not a pair' }),
    ).toBeNull()

    const rejected = region(server.rows[2].id)
    expect(
      within(rejected).getByRole('button', { name: 'Restore pair' }),
    ).toBeInTheDocument()
    expect(
      within(rejected).queryByRole('button', { name: 'Confirm pair' }),
    ).toBeNull()
    expect(
      within(rejected).getByText(
        'Inactive. This pair will not be suggested again automatically.',
      ),
    ).toBeInTheDocument()
    expect(
      within(rejected).getByText(
        'Restore confirms the pair in the direction shown above.',
      ),
    ).toBeInTheDocument()

    // Every attached row has a visible Flip direction button. (rows[1] is
    // doc-t2's relation and does not belong on doc-t's page.)
    for (const r of [server.rows[0], server.rows[2]]) {
      expect(
        within(region(r.id)).getByRole('button', { name: 'Flip direction' }),
      ).toBeInTheDocument()
    }
  })

  it('loading empty and retry are distinct', async () => {
    const server = createServer([])
    const first = server.gate('docId=doc-t')
    renderPanel({ docId: 'doc-t' })

    expect(screen.getByText('Loading relations…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Link' })).toBeDisabled()
    expect(
      screen.queryByText('No translation-pair relations for this document.'),
    ).toBeNull()

    await act(async () => {
      first.reject(new Error('boom'))
    })
    await waitFor(() => {
      expect(screen.getByText('Could not load relations.')).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
    expect(
      screen.queryByText('No translation-pair relations for this document.'),
    ).toBeNull()

    const second = server.gate('docId=doc-t')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await act(async () => {
      second.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, relations: [] }),
      })
    })
    await waitFor(() => {
      expect(
        screen.getByText('No translation-pair relations for this document.'),
      ).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Link' })).toBeEnabled()
    expect(screen.queryByText('Could not load relations.')).toBeNull()
    expect(screen.queryByText('Loading relations…')).toBeNull()
  })

  it('global queue omits rejected history and form', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
      [
        doc('doc-r1', 'ext_r1', 'R1', 'zh'),
        doc('doc-r2', 'ext_r2', 'R2', 'en'),
        'rejected',
      ],
    ])
    renderPanel()

    await waitFor(() => region(server.rows[0].id))
    const relCalls = server.calls.filter((c) =>
      String(c.url).includes('/api/admin/relations'),
    )
    expect(relCalls).toHaveLength(2)
    const statuses = relCalls.map((c) =>
      new URL(c.url, 'http://localhost').searchParams.get('status'),
    )
    expect(statuses).toEqual(['suggested', 'confirmed'])
    expect(
      screen.queryByRole('heading', {
        name: 'Link a translation pair manually',
      }),
    ).toBeNull()
    expect(screen.queryByRole('button', { name: 'Restore pair' })).toBeNull()
    expect(screen.queryByText(/ext_r1/)).not.toBeInTheDocument()

    // Global empty copy: only a rejected row exists, so the queue is empty.
    createServer([
      [
        doc('doc-r1', 'ext_r1', 'R1', 'zh'),
        doc('doc-r2', 'ext_r2', 'R2', 'en'),
        'rejected',
      ],
    ])
    const { unmount: unmountEmpty } = render(
      <ChakraProvider>
        <RelationsPanel />
      </ChakraProvider>,
    )
    await waitFor(() => {
      expect(
        screen.getByText('No translation-pair suggestions.'),
      ).toBeInTheDocument()
    })
    unmountEmpty()
  })

  it('ignores old document loads', async () => {
    const docA = doc('doc-a', 'ext_a', 'A', 'en')
    const docB = doc('doc-b', 'ext_b', 'B', 'es')
    const server = createServer([
      [docA, docO, 'suggested'],
      [
        docB,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    const old = server.gate('docId=doc-a')
    const { rerender } = renderPanel({ docId: 'doc-a' })

    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-b' />
      </ChakraProvider>,
    )
    const bRow = await waitFor(() => region(server.rows[1].id))
    expect(within(bRow).getByText('confirmed')).toBeInTheDocument()

    // The stale A response arrives after navigation (the mock ignores abort).
    await act(async () => {
      old.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            relations: [server.rebuildRow(server.rows[0])],
          }),
      })
      await old.promise.catch(() => {})
    })
    expect(screen.queryByText(/ext_a/)).not.toBeInTheDocument()
    expect(within(bRow).getByText('confirmed')).toBeInTheDocument()
    expect(screen.queryByText('Could not load relations.')).toBeNull()
  })

  it('ignores old document load failures', async () => {
    const docA = doc('doc-a', 'ext_a', 'A', 'en')
    const docB = doc('doc-b', 'ext_b', 'B', 'es')
    const server = createServer([
      [docA, docO, 'suggested'],
      [
        docB,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    const old = server.gate('docId=doc-a')
    const { rerender } = renderPanel({ docId: 'doc-a' })

    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-b' />
      </ChakraProvider>,
    )
    const bRow = await waitFor(() => region(server.rows[1].id))

    await act(async () => {
      old.reject(new Error('old load failed'))
      await old.promise.catch(() => {})
    })
    expect(within(bRow).getByText('confirmed')).toBeInTheDocument()
    expect(screen.queryByText('Could not load relations.')).toBeNull()
  })

  it('aborts the outstanding request on unmount', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    server.gate('docId=doc-t')
    const { unmount } = renderPanel({ docId: 'doc-t' })
    unmount()
    const call = server.calls.find((c) => String(c.url).includes('docId=doc-t'))
    expect(call.init.signal.aborted).toBe(true)
  })

  it('warning uses only confirmed original edges', async () => {
    // Suggested original: no warning.
    const suggested = createServer([[docO, docT, 'suggested']])
    const r1 = renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(suggested.rows[0].id))
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()
    r1.unmount()

    // Rejected original: no warning.
    const rejected = createServer([[docO, docT, 'rejected']])
    const r2 = renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(rejected.rows[0].id))
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()
    r2.unmount()

    // Confirmed translation: no warning.
    const confirmedT = createServer([
      [
        docT,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    const r3 = renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(confirmedT.rows[0].id))
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()
    r3.unmount()

    // Confirmed original: warning.
    createServer([
      [
        docT,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-o' })
    await waitFor(() => {
      expect(screen.getByText(ORPHAN_NOTE)).toBeInTheDocument()
    })
  })
})
