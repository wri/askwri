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

describe('RelationsPanel workflows (issue #325 stage B)', () => {
  /** After a mutation, wait until its reload completed (writes re-enabled)
   * before issuing the next interaction. */
  const awaitEnabled = async (id: string) => {
    await waitFor(() => {
      expect(
        within(region(id)).getByRole('button', { name: 'Flip direction' }),
      ).toBeEnabled()
    })
  }

  const input = () => screen.getByLabelText('counterpart external id')

  it('actions update returned state and survive reload', async () => {
    const cases: Array<[string, string, string, string, boolean, string[]]> = [
      [
        'suggested confirm',
        'suggested',
        'confirm',
        'confirmed',
        false,
        ['Unlink'],
      ],
      [
        'suggested reject',
        'suggested',
        'reject',
        'rejected',
        false,
        ['Restore pair'],
      ],
      [
        'suggested flip',
        'suggested',
        'flip',
        'suggested',
        true,
        ['Confirm pair', 'Not a pair'],
      ],
      [
        'confirmed unlink',
        'confirmed',
        'unlink',
        'rejected',
        false,
        ['Restore pair'],
      ],
      ['confirmed flip', 'confirmed', 'flip', 'confirmed', true, ['Unlink']],
      [
        'rejected confirm',
        'rejected',
        'confirm',
        'confirmed',
        false,
        ['Unlink'],
      ],
      ['rejected flip', 'rejected', 'flip', 'rejected', true, ['Restore pair']],
    ]
    for (const [
      label,
      seedStatus,
      action,
      expectedStatus,
      flip,
      expectedActions,
    ] of cases) {
      void label
      const extra =
        seedStatus === 'confirmed'
          ? { source: 'human', confidence: null, signals: {} }
          : seedStatus === 'rejected'
            ? { reviewedBy: 'tester', reviewedAt: '2026-12-07T10:00:00Z' }
            : {}
      const server = createServer([[docT, docO, seedStatus, extra]])
      const { unmount } = renderPanel({ docId: 'doc-t' })
      const row = await waitFor(() => region(server.rows[0].id))

      fireEvent.click(
        within(row).getByRole('button', {
          name:
            action === 'confirm' && seedStatus === 'rejected'
              ? 'Restore pair'
              : action === 'confirm'
                ? 'Confirm pair'
                : action === 'reject'
                  ? 'Not a pair'
                  : action === 'unlink'
                    ? 'Unlink'
                    : 'Flip direction',
        }),
      )

      await waitFor(() => {
        const patch = server.calls.find((call) => call.init?.method === 'PATCH')
        expect(patch).toBeTruthy()
        expect(patch!.init.body).toBe(JSON.stringify({ action }))
      })
      const after = await waitFor(() => {
        const r = region(server.rows[0].id)
        expect(within(r).getByText(expectedStatus)).toBeInTheDocument()
        return r
      })
      expect(
        within(after).getByRole('button', { name: 'Flip direction' }),
      ).toBeInTheDocument()
      for (const name of expectedActions) {
        expect(within(after).getByRole('button', { name })).toBeInTheDocument()
      }
      if (flip) {
        expect(within(after).getByText('Original Title')).toBeInTheDocument() // doc-o title now on the original line either way; assert links swapped
        const hrefs = within(after)
          .getAllByRole('link')
          .map((a) => a.getAttribute('href'))
        expect(hrefs).toContain('/admin/documents/doc-t')
        expect(hrefs).toContain('/admin/documents/doc-o')
      }
      // Provenance survives: system suggestions keep their evidence.
      if (seedStatus === 'suggested') {
        expect(within(after).getByText(/Source: system/)).toBeInTheDocument()
        expect(within(after).getByText(/confidence 0\.98/)).toBeInTheDocument()
      }
      // Persisted: remount and reload shows the same state.
      unmount()
      renderPanel({ docId: 'doc-t' })
      const reloaded = await waitFor(() => region(server.rows[0].id))
      expect(within(reloaded).getByText(expectedStatus)).toBeInTheDocument()
    }
  })

  it('incident sequence keeps the same id', async () => {
    const server = createServer([
      [
        docT,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    const { unmount } = renderPanel({ docId: 'doc-t' })
    const row = await waitFor(() => region(server.rows[0].id))
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()

    // Unlink: confirmed -> rejected, same row visible.
    fireEvent.click(within(row).getByRole('button', { name: 'Unlink' }))
    await waitFor(() => {
      const r = region(server.rows[0].id)
      expect(within(r).getByText('rejected')).toBeInTheDocument()
    })
    await awaitEnabled(server.rows[0].id)
    expect(
      screen.getAllByRole('region', { name: `Relation ${server.rows[0].id}` }),
    ).toHaveLength(1)
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()

    // Flip rejected: still rejected, direction swapped.
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Flip direction',
      }),
    )
    await waitFor(() => {
      const r = region(server.rows[0].id)
      expect(within(r).getByText('rejected')).toBeInTheDocument()
      expect(within(r).getAllByText('— this document')).toHaveLength(1)
      // doc-t is now the original side
      expect(
        within(r).getByText('Original:').parentElement?.textContent,
      ).toContain('ext_t')
    })
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()

    await awaitEnabled(server.rows[0].id)

    // Restore: confirmed in displayed direction -> warning appears.
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Restore pair',
      }),
    )
    await waitFor(() => {
      expect(
        within(region(server.rows[0].id)).getByText('confirmed'),
      ).toBeInTheDocument()
    })
    await awaitEnabled(server.rows[0].id)
    expect(screen.getByText(ORPHAN_NOTE)).toBeInTheDocument()

    // A subsequent confirmed flip removes the warning.
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Flip direction',
      }),
    )
    await waitFor(() => {
      expect(
        within(region(server.rows[0].id)).getByText('confirmed'),
      ).toBeInTheDocument()
    })
    await awaitEnabled(server.rows[0].id)
    expect(screen.queryByText(ORPHAN_NOTE)).not.toBeInTheDocument()

    // Rejected rows remain visible after reload on either endpoint page.
    await act(async () => {
      fireEvent.click(
        within(region(server.rows[0].id)).getByRole('button', {
          name: 'Unlink',
        }),
      )
    })
    await awaitEnabled(server.rows[0].id)
    unmount()
    renderPanel({ docId: 'doc-o' })
    await waitFor(() => region(server.rows[0].id))
    expect(
      within(region(server.rows[0].id)).getByText('rejected'),
    ).toBeInTheDocument()
  })

  it('manual directions match their labels', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docT2,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))

    expect(
      screen.getByText(
        'This document is the translation; counterpart is the original',
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText(
        'This document is the original; counterpart is the translation',
      ),
    ).toBeInTheDocument()

    fireEvent.change(input(), { target: { value: 'ext_o2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))

    await waitFor(() => {
      const lookup = server.calls.find((c) =>
        String(c.url).includes('/api/admin/documents?search='),
      )
      expect(lookup).toBeTruthy()
      expect(lookup!.url).toBe(
        `/api/admin/documents?search=${encodeURIComponent('ext_o2')}&limit=500`,
      )
    })
    await waitFor(() => {
      const post = server.calls.find((c) => c.init?.method === 'POST')
      expect(post).toBeTruthy()
      expect(JSON.parse(post!.init.body)).toEqual({
        translationDocId: 'doc-t',
        originalDocId: 'doc-o2',
      })
    })
    // Returned row displayed immediately, input cleared, GET refreshed.
    await waitFor(() => {
      expect(screen.queryByDisplayValue('ext_o2')).toBeNull()
    })
    const gets = server.calls.filter(
      (c) =>
        (c.init?.method ?? 'GET') === 'GET' &&
        String(c.url).includes('docId=doc-t'),
    )
    expect(gets.length).toBeGreaterThanOrEqual(2)

    // Second radio: this document is the original.
    fireEvent.change(input(), { target: { value: 'ext_o' } })
    fireEvent.click(
      screen.getByLabelText(
        'This document is the original; counterpart is the translation',
      ),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    await waitFor(() => {
      const posts = server.calls.filter((c) => c.init?.method === 'POST')
      expect(posts).toHaveLength(2)
      expect(JSON.parse(posts[1].init.body)).toEqual({
        translationDocId: 'doc-o',
        originalDocId: 'doc-t',
      })
    })
  })

  it('manual revival fallback keeps same id', async () => {
    const server = createServer([
      [
        docT,
        docO,
        'rejected',
        { reviewedBy: 'tester', reviewedAt: '2026-12-07T10:00:00Z' },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))

    // Reverse manual POST: doc-t as original, doc-o as translation.
    fireEvent.change(input(), { target: { value: 'ext_o' } })
    fireEvent.click(
      screen.getByLabelText(
        'This document is the original; counterpart is the translation',
      ),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))

    await waitFor(() => {
      const r = region(server.rows[0].id)
      expect(within(r).getByText('confirmed')).toBeInTheDocument()
      expect(within(r).getByText(/Source: human/)).toBeInTheDocument()
      // Original role is now doc-t.
      expect(
        within(r).getByText('Original:').parentElement?.textContent,
      ).toContain('ext_t')
    })
    expect(
      screen.getAllByRole('region', { name: `Relation ${server.rows[0].id}` }),
    ).toHaveLength(1)
    // Persisted reload keeps the revived row.
    renderPanel({ docId: 'doc-o' })
    const reloaded = await waitFor(() => region(server.rows[0].id))
    expect(within(reloaded).getByText('confirmed')).toBeInTheDocument()
  })

  it('manual lookup rejects empty missing and self ids', async () => {
    const server = createServer([
      // substring match registered before the exact-match doc; the row is
      // attached to doc-t so it appears on the rendered page
      [doc('doc-tp', 'ext_t_plus', 'T Plus', 'en'), docT, 'suggested'],
      [
        docT,
        docO2,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))

    // Empty input.
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    expect(await screen.findByText('Enter an external id.')).toBeInTheDocument()
    expect(server.calls.some((c) => c.init?.method === 'POST')).toBe(false)

    // Missing document.
    fireEvent.change(input(), { target: { value: 'nope-ext' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    expect(
      await screen.findByText('No document with external id "nope-ext".'),
    ).toBeInTheDocument()
    expect(input()).toHaveValue('nope-ext')
    expect(server.calls.some((c) => c.init?.method === 'POST')).toBe(false)

    // Self link rejected before POST; substring match must not win.
    fireEvent.change(input(), { target: { value: 'ext_t' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    expect(
      await screen.findByText('A document cannot be linked to itself.'),
    ).toBeInTheDocument()
    expect(input()).toHaveValue('ext_t')
    expect(server.calls.some((c) => c.init?.method === 'POST')).toBe(false)
  })

  it('conflicts refresh without hiding the row or clearing input', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docO2,
        docT,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))
    const getsBefore = server.calls.filter(
      (c) => (c.init?.method ?? 'GET') === 'GET',
    ).length

    // PATCH 409.
    server.failNext(String(server.rows[0].id), 409, 'pair conflict message')
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Confirm pair',
      }),
    )
    expect(await screen.findByText('pair conflict message')).toBeInTheDocument()
    expect(
      within(region(server.rows[0].id)).getByText('suggested'),
    ).toBeInTheDocument()
    const getsAfterPatch = server.calls.filter(
      (c) => (c.init?.method ?? 'GET') === 'GET',
    ).length
    expect(getsAfterPatch).toBeGreaterThan(getsBefore) // fresh document GET
    await awaitEnabled(server.rows[0].id)

    // POST 409 keeps the input. (The doc-t/doc-o pair already exists as a
    // suggested row, so the mock itself answers the conflict.)
    fireEvent.change(input(), { target: { value: 'ext_o' } })
    const inputGetsBefore = server.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    expect(await screen.findByText('pair conflict')).toBeInTheDocument()
    expect(input()).toHaveValue('ext_o')
    expect(server.calls.length).toBeGreaterThan(inputGetsBefore) // refresh ran

    // And if that refresh fails, writes stay disabled until Retry.
    const server2 = createServer([[docT, docO, 'suggested']])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server2.rows[0].id))
    server2.failNext(String(server2.rows[0].id), 409, 'stale')
    server2.failNext('docId=doc-t', 500, 'refresh exploded')
    fireEvent.click(
      within(region(server2.rows[0].id)).getByRole('button', {
        name: 'Confirm pair',
      }),
    )
    expect(await screen.findByText('stale')).toBeInTheDocument()
    await waitFor(() => {
      expect(
        within(region(server2.rows[0].id)).getByRole('button', {
          name: 'Flip direction',
        }),
      ).toBeDisabled()
    })
  })

  it('mutation failure retains prior state', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))
    const getsBefore = server.calls.filter(
      (c) => (c.init?.method ?? 'GET') === 'GET',
    ).length

    server.failNext(String(server.rows[0].id), 500, 'server exploded')
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Confirm pair',
      }),
    )
    expect(await screen.findByText('server exploded')).toBeInTheDocument()
    expect(
      within(region(server.rows[0].id)).getByText('suggested'),
    ).toBeInTheDocument()
    // No automatic reload after a mutation failure.
    const getsAfter = server.calls.filter(
      (c) => (c.init?.method ?? 'GET') === 'GET',
    ).length
    expect(getsAfter).toBe(getsBefore)
    // Input retained after a failed manual link.
    fireEvent.change(input(), { target: { value: 'ext_o' } })
    server.failNext('/api/admin/relations', 500, 'server exploded')
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    expect(await screen.findByText('server exploded')).toBeInTheDocument()
    expect(input()).toHaveValue('ext_o')
  })

  it('serializes all panel writes through reload', async () => {
    const server = createServer([
      [docT, docO, 'suggested'],
      [
        docO2,
        docT,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))

    const patchGate = server.gate(String(server.rows[0].id))
    const row1 = region(server.rows[0].id)
    const confirmButton = within(row1).getByRole('button', {
      name: 'Confirm pair',
    })
    fireEvent.click(confirmButton)
    // Double-click and cross-row click in the same tick: still one write.
    fireEvent.click(confirmButton)
    fireEvent.click(
      within(region(server.rows[1].id)).getByRole('button', {
        name: 'Unlink',
      }),
    )

    // Everything disabled while the mutation and its reload are pending.
    const everythingDisabled = () => {
      for (const b of screen.getAllByRole('button')) {
        if (b.textContent === 'Retry') continue
        expect(b).toBeDisabled()
      }
      expect(input()).toBeDisabled()
    }
    everythingDisabled()
    expect(server.calls.filter((c) => c.init?.method === 'PATCH')).toHaveLength(
      1,
    )

    await act(async () => {
      // The store must agree with the resolved response: the reload GET reads it.
      server.rows[0].status = 'confirmed'
      server.rows[0].reviewedBy = 'tester'
      server.rows[0].reviewedAt = '2026-12-07T12:00:00Z'
      patchGate.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            relation: server.rebuildRow(server.rows[0]),
          }),
      })
      await patchGate.promise
    })
    // Controls reenable only after the reload GET completes.
    await waitFor(() => {
      expect(
        within(region(server.rows[0].id)).getByRole('button', {
          name: 'Unlink',
        }),
      ).toBeEnabled()
    })
  })

  it('keeps committed state when refresh fails', async () => {
    const server = createServer([
      [
        docT,
        docO,
        'confirmed',
        { source: 'human', confidence: null, signals: {} },
      ],
    ])
    renderPanel({ docId: 'doc-t' })
    const row = await waitFor(() => region(server.rows[0].id))

    // Gate the reload GET; the PATCH resolves first.
    const getGate = server.gate('docId=doc-t')
    fireEvent.click(within(row).getByRole('button', { name: 'Unlink' }))
    // Returned state visible BEFORE the GET completes.
    await waitFor(() => {
      expect(
        within(region(server.rows[0].id)).getByText('rejected'),
      ).toBeInTheDocument()
    })
    expect(screen.getByText('Unlinked.')).toBeInTheDocument()

    await act(async () => {
      getGate.reject(new Error('refresh failed'))
      await getGate.promise.catch(() => {})
    })
    expect(
      await screen.findByText('Relations could not be refreshed.'),
    ).toBeInTheDocument()
    expect(screen.getByText('Unlinked.')).toBeInTheDocument()
    expect(
      within(region(server.rows[0].id)).getByText('rejected'),
    ).toBeInTheDocument()
    expect(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Restore pair',
      }),
    ).toBeDisabled()

    // Retry success reenables writes without resending the PATCH.
    const patches = server.calls.filter(
      (c) => c.init?.method === 'PATCH',
    ).length
    const retryGet = server.gate('docId=doc-t')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await act(async () => {
      retryGet.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            relations: server.rows.map(server.rebuildRow),
          }),
      })
      await retryGet.promise
    })
    await waitFor(() => {
      expect(
        within(region(server.rows[0].id)).getByRole('button', {
          name: 'Restore pair',
        }),
      ).toBeEnabled()
    })
    expect(server.calls.filter((c) => c.init?.method === 'PATCH')).toHaveLength(
      patches,
    )
    expect(screen.queryByText('Relations could not be refreshed.')).toBeNull()
  })

  it('keeps committed POST state when refresh fails (input cleared)', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    const first = renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server.rows[0].id))

    // The reload GET is deferred; the POST itself resolves immediately.
    // doc-o2 has no relation yet — register it so the lookup can find it.
    server.docs.set('doc-o2', docO2)
    const getGate = server.gate('docId=doc-t')
    fireEvent.change(input(), { target: { value: 'ext_o2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    // POST committed: input cleared even though the reload fails.
    await waitFor(() => {
      expect(screen.queryByDisplayValue('ext_o2')).toBeNull()
    })
    await act(async () => {
      getGate.reject(new Error('refresh failed'))
      await getGate.promise.catch(() => {})
    })
    expect(
      await screen.findByText('Relations could not be refreshed.'),
    ).toBeInTheDocument()
    expect(screen.getByText('Linked.')).toBeInTheDocument()
    expect(input()).toHaveValue('')

    // A failed POST never clears the input.
    first.unmount()
    const server2 = createServer([[docT, docO, 'suggested']])
    renderPanel({ docId: 'doc-t' })
    await waitFor(() => region(server2.rows[0].id))
    const postGate = server2.gate('/api/admin/relations')
    fireEvent.change(input(), { target: { value: 'ext_o3' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    await act(async () => {
      postGate.reject(new Error('post failed'))
      await postGate.promise.catch(() => {})
    })
    expect(input()).toHaveValue('ext_o3')
  })

  it('ignores old document mutation completion', async () => {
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
    const patchGate = server.gate(String(server.rows[0].id))
    const { rerender } = renderPanel({ docId: 'doc-a' })
    await waitFor(() => region(server.rows[0].id))

    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Confirm pair',
      }),
    )
    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-b' />
      </ChakraProvider>,
    )
    const bRow = await waitFor(() => region(server.rows[1].id))
    const getsWithDocA = server.calls.filter(
      (c) =>
        String(c.url).includes('docId=doc-a') &&
        (c.init?.method ?? 'GET') === 'GET',
    ).length

    await act(async () => {
      patchGate.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            relation: server.rebuildRow({
              ...server.rows[0],
              status: 'confirmed',
            }),
          }),
      })
      await patchGate.promise
    })
    await act(async () => {}) // let any stale work settle
    expect(screen.queryByText(/ext_a/)).not.toBeInTheDocument()
    expect(within(bRow).getByText('confirmed')).toBeInTheDocument()
    expect(within(bRow).getByRole('button', { name: 'Unlink' })).toBeEnabled()
    expect(screen.queryByText('Pair confirmed.')).not.toBeInTheDocument()
    expect(
      screen.queryByText('Could not load relations.'),
    ).not.toBeInTheDocument()
    // No stale reload for doc-a was issued after navigation.
    const getsWithDocAAfter = server.calls.filter(
      (c) =>
        String(c.url).includes('docId=doc-a') &&
        (c.init?.method ?? 'GET') === 'GET',
    ).length
    expect(getsWithDocAAfter).toBe(getsWithDocA)
  })

  it('ignores old document POST lookup completion', async () => {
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
    const lookupGate = server.gate('/api/admin/documents?search=')
    const { rerender } = renderPanel({ docId: 'doc-a' })
    await waitFor(() => region(server.rows[0].id))

    fireEvent.change(input(), { target: { value: 'ext_o' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-b' />
      </ChakraProvider>,
    )
    const bRow = await waitFor(() => region(server.rows[1].id))
    const postsBefore = server.calls.filter(
      (c) => c.init?.method === 'POST',
    ).length

    await act(async () => {
      lookupGate.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            items: [{ id: 'doc-o', externalId: 'ext_o' }],
          }),
      })
      await lookupGate.promise
    })
    await act(async () => {})
    expect(server.calls.filter((c) => c.init?.method === 'POST')).toHaveLength(
      postsBefore,
    )
    expect(within(bRow).getByRole('button', { name: 'Unlink' })).toBeEnabled()
    expect(screen.queryByText('Linked.')).not.toBeInTheDocument()

    // Old lookup REJECTION after navigation: no stale error, writes stay
    // enabled. Submit a fresh lookup on doc-a whose gate stays pending across
    // the navigation, then reject it.
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Link' })).toBeEnabled()
    })
    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-a' />
      </ChakraProvider>,
    )
    await waitFor(() => region(server.rows[0].id))
    const staleGate = server.gate('/api/admin/documents?search=')
    fireEvent.change(input(), { target: { value: 'ext_o' } })
    fireEvent.click(screen.getByRole('button', { name: 'Link' }))
    rerender(
      <ChakraProvider>
        <RelationsPanel docId='doc-b' />
      </ChakraProvider>,
    )
    const bRow2 = await waitFor(() => region(server.rows[1].id))
    await act(async () => {
      staleGate.reject(new Error('old lookup failed'))
      await staleGate.promise.catch(() => {})
    })
    await act(async () => {})
    expect(screen.queryByText('old lookup failed')).not.toBeInTheDocument()
    expect(
      screen.queryByText('Could not load relations.'),
    ).not.toBeInTheDocument()
    expect(within(bRow2).getByRole('button', { name: 'Unlink' })).toBeEnabled()
    expect(input()).toBeEnabled()
  })

  it.each(['PATCH', 'POST', 'lookup'])(
    'navigation isolates pending %s work and its busy gate',
    async (kind) => {
      const server = createServer([
        [docT, docO, 'suggested'],
        [docT2, docO2, 'suggested'],
      ])
      const { rerender } = renderPanel({ docId: docT.id })
      await waitFor(() => region(server.rows[0].id))
      fireEvent.click(
        screen.getByLabelText(
          'This document is the original; counterpart is the translation',
        ),
      )
      const old = server.gate(
        kind === 'PATCH'
          ? server.rows[0].id
          : kind === 'POST'
            ? '/api/admin/relations'
            : '/api/admin/documents?search=',
      )
      if (kind === 'PATCH') {
        fireEvent.click(
          within(region(server.rows[0].id)).getByRole('button', {
            name: 'Confirm pair',
          }),
        )
      } else {
        fireEvent.change(input(), { target: { value: docO.externalId } })
        fireEvent.click(screen.getByRole('button', { name: 'Link' }))
      }
      await waitFor(() =>
        expect(
          server.calls.some((c) =>
            kind === 'lookup'
              ? c.url.includes('/api/admin/documents?search=')
              : c.init?.method === kind,
          ),
        ).toBe(true),
      )
      rerender(
        <ChakraProvider>
          <RelationsPanel docId={docT2.id} />
        </ChakraProvider>,
      )
      await waitFor(() => region(server.rows[1].id))
      // A hung request on the abandoned document must not block B.
      expect(input()).toBeEnabled()
      expect(
        screen.getByLabelText(
          'This document is the translation; counterpart is the original',
        ),
      ).toBeChecked()
      fireEvent.change(input(), { target: { value: 'B form draft' } })
      const current = server.gate(server.rows[1].id)
      fireEvent.click(
        within(region(server.rows[1].id)).getByRole('button', {
          name: 'Confirm pair',
        }),
      )
      expect(input()).toBeDisabled()
      await act(async () => {
        old.reject(new Error('abandoned request failed'))
        await old.promise.catch(() => {})
      })
      // An old finally must not release B's in-flight gate or alter its form.
      expect(input()).toBeDisabled()
      expect(input()).toHaveValue('B form draft')
      expect(
        screen.queryByText('abandoned request failed'),
      ).not.toBeInTheDocument()
      await act(async () => {
        current.reject(new Error('current request failed'))
        await current.promise.catch(() => {})
      })
      expect(input()).toBeEnabled()
    },
  )

  it.each(['PATCH', 'POST', 'lookup'])(
    'ignores abandoned %s completion after navigating away and back',
    async (kind) => {
      const server = createServer([[docT, docO, 'suggested']])
      const { rerender } = renderPanel({ docId: docT.id })
      await waitFor(() => region(server.rows[0].id))
      const old = server.gate(
        kind === 'PATCH'
          ? server.rows[0].id
          : kind === 'POST'
            ? '/api/admin/relations'
            : '/api/admin/documents?search=',
      )
      if (kind === 'PATCH') {
        fireEvent.click(
          within(region(server.rows[0].id)).getByRole('button', {
            name: 'Confirm pair',
          }),
        )
      } else {
        fireEvent.change(input(), { target: { value: docO.externalId } })
        fireEvent.click(screen.getByRole('button', { name: 'Link' }))
      }
      if (kind === 'POST') {
        await waitFor(() =>
          expect(server.calls.some((c) => c.init?.method === 'POST')).toBe(
            true,
          ),
        )
      }
      rerender(
        <ChakraProvider>
          <RelationsPanel docId={docT2.id} />
        </ChakraProvider>,
      )
      await screen.findByText(
        'No translation-pair relations for this document.',
      )
      rerender(
        <ChakraProvider>
          <RelationsPanel docId={docT.id} />
        </ChakraProvider>,
      )
      await waitFor(() => region(server.rows[0].id))
      fireEvent.change(input(), { target: { value: 'current visit draft' } })
      const callsBefore = server.calls.length
      await act(async () => {
        old.resolve({
          ok: true,
          status: 200,
          json: () =>
            Promise.resolve(
              kind !== 'lookup'
                ? {
                    ok: true,
                    relation: server.rebuildRow({
                      ...server.rows[0],
                      status: 'confirmed',
                    }),
                  }
                : {
                    ok: true,
                    items: [{ id: docO.id, externalId: docO.externalId }],
                  },
            ),
        })
        await old.promise
      })
      expect(server.calls).toHaveLength(callsBefore)
      expect(
        within(region(server.rows[0].id)).getByText('suggested'),
      ).toBeInTheDocument()
      expect(screen.queryByText('Pair confirmed.')).not.toBeInTheDocument()
      expect(screen.queryByText('pair conflict')).not.toBeInTheDocument()
      expect(screen.queryByText('Linked.')).not.toBeInTheDocument()
      expect(input()).toHaveValue('current visit draft')
    },
  )

  it('does not reload an unmounted panel after a mutation completes', async () => {
    const server = createServer([[docT, docO, 'suggested']])
    const { unmount } = renderPanel({ docId: docT.id })
    await waitFor(() => region(server.rows[0].id))
    const old = server.gate(server.rows[0].id)
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', {
        name: 'Confirm pair',
      }),
    )
    unmount()
    const callsBefore = server.calls.length
    await act(async () => {
      old.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({
            ok: true,
            relation: server.rebuildRow({
              ...server.rows[0],
              status: 'confirmed',
            }),
          }),
      })
      await old.promise
    })
    expect(server.calls).toHaveLength(callsBefore)
  })

  it('retains committed rows throughout a failed Retry and a later successful Retry', async () => {
    const server = createServer([[docT, docO, 'confirmed']])
    renderPanel({ docId: docT.id })
    await waitFor(() => region(server.rows[0].id))
    server.failNext('docId=doc-t', 500, 'refresh failed')
    fireEvent.click(
      within(region(server.rows[0].id)).getByRole('button', { name: 'Unlink' }),
    )
    await screen.findByText('Relations could not be refreshed.')
    const retry = server.gate('docId=doc-t')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(
      within(region(server.rows[0].id)).getByText('rejected'),
    ).toBeInTheDocument()
    expect(screen.getByText('Unlinked.')).toBeInTheDocument()
    expect(input()).toBeDisabled()
    await act(async () => {
      retry.reject(new Error('retry failed'))
      await retry.promise.catch(() => {})
    })
    expect(
      within(region(server.rows[0].id)).getByText('rejected'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('Relations could not be refreshed.'),
    ).toBeInTheDocument()
    expect(input()).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(input()).toBeEnabled())
    expect(server.calls.filter((c) => c.init?.method === 'PATCH')).toHaveLength(
      1,
    )
  })
})
