import { render, screen, fireEvent, act } from '@testing-library/react'
import '@testing-library/jest-dom'
import UploadPage from '@/app/admin/upload/page'
import ChakraProvider from '@/app/Providers/ChakraProvider'

jest.mock('next/navigation', () => ({
  useParams: () => ({}),
  useRouter: () => ({
    push: jest.fn(),
    replace: jest.fn(),
    refresh: jest.fn(),
  }),
  usePathname: () => '/admin/upload',
  useSearchParams: () => ({ get: () => null }),
}))

// Mirrors the page's poll interval. Deliberately hard-coded — do not import
// the page's private constant; keep the test decoupled.
const POLL_INTERVAL_MS_TEST = 5000

const healthOk = {
  ok: true,
  json: () =>
    Promise.resolve({
      ok: true,
      health: {
        queueDepth: 0,
        lastProcessedAt: null,
        intakeBacklog: 0,
        status: 'idle',
      },
    }),
}

// Build a File whose .name ends in .pdf (contents irrelevant — server validates,
// which we mock).
const pdf = (name: string) =>
  new File(['%PDF-1.4'], name, { type: 'application/pdf' })

const renderPage = () =>
  render(
    <ChakraProvider>
      <UploadPage />
    </ChakraProvider>,
  )

afterEach(() => {
  jest.restoreAllMocks()
})

describe('UploadPage — dropzone + per-file results', () => {
  it('drops PDFs, uploads them one request per file, and lists each accepted file', async () => {
    const fetchMock = jest.fn((url: string, init?: any) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake') {
        const file = (init.body as FormData).get('files') as File
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [file.name] }),
        })
      }
      // documents poll — nothing registered yet
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [], total: 0 }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [pdf('a.pdf'), pdf('b.pdf')] },
      })
    })

    await screen.findByText('a.pdf')
    expect(screen.getByText('b.pdf')).toBeInTheDocument()
    // One multipart POST per file, each carrying exactly that file
    const posts = fetchMock.mock.calls.filter(
      (c) => c[0] === '/api/admin/intake',
    )
    expect(posts).toHaveLength(2)
    for (const post of posts) {
      expect(post[1].body).toBeInstanceOf(FormData)
      expect((post[1].body as FormData).getAll('files')).toHaveLength(1)
    }
  })

  it('rejects non-PDF drops with a message and does not upload them', async () => {
    const fetchMock = jest.fn((url: string) =>
      url === '/api/admin/worker-health'
        ? Promise.resolve(healthOk)
        : Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ ok: true, items: [] }),
          }),
    )
    global.fetch = fetchMock as any
    renderPage()

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: {
          files: [new File(['x'], 'notes.txt', { type: 'text/plain' })],
        },
      })
    })

    await screen.findByText(/Skipped non-PDF/i)
    expect(fetchMock).not.toHaveBeenCalledWith(
      '/api/admin/intake',
      expect.anything(),
    )
  })

  it('uploads the good files and reports a rejected file by name', async () => {
    const fetchMock = jest.fn((url: string, init?: any) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake') {
        const file = (init.body as FormData).get('files') as File
        if (file.name === 'bad.pdf') {
          return Promise.resolve({
            ok: false,
            status: 400,
            json: () =>
              Promise.resolve({ ok: false, error: 'bad.pdf: not a valid PDF' }),
          })
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [file.name] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [pdf('ok.pdf'), pdf('bad.pdf')] },
      })
    })

    // The good file landed and is tracked…
    await screen.findByText('ok.pdf')
    // …the bad one is reported by name and is NOT in the session list.
    await screen.findByText(/bad\.pdf: not a valid PDF/i)
    expect(screen.getByText(/1 file\(s\) failed/i)).toBeInTheDocument()
  })

  it('rejects an oversized file client-side without a request', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['small.pdf'] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    const huge = pdf('huge.pdf')
    Object.defineProperty(huge, 'size', { value: 101 * 1024 * 1024 })

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [pdf('small.pdf'), huge] },
      })
    })

    await screen.findByText('small.pdf')
    await screen.findByText(/huge\.pdf: file too large \(max 100MB\)/i)
    // Only the small file was POSTed
    const posts = fetchMock.mock.calls.filter(
      (c) => c[0] === '/api/admin/intake',
    )
    expect(posts).toHaveLength(1)
  })

  it('shows per-file progress while a multi-file upload is in flight', async () => {
    let resolveFirst: (v: any) => void
    const firstIntake = new Promise((r) => {
      resolveFirst = r
    })
    let intakeCalls = 0
    const fetchMock = jest.fn((url: string, init?: any) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake') {
        intakeCalls++
        const file = (init.body as FormData).get('files') as File
        const ok = {
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [file.name] }),
        }
        // Hold the FIRST file's request open so the progress label is observable.
        return intakeCalls === 1
          ? firstIntake.then(() => ok)
          : Promise.resolve(ok)
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    fireEvent.drop(zone, {
      dataTransfer: { files: [pdf('a.pdf'), pdf('b.pdf')] },
    })

    await screen.findByText('Uploading 1 of 2…')
    await act(async () => {
      resolveFirst!(undefined)
    })
    await screen.findByText('b.pdf')
    expect(screen.getByText('a.pdf')).toBeInTheDocument()
  })

  it('uploads the PDFs AND keeps the skip message on a mixed drop', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['a.pdf'] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: {
          files: [
            pdf('a.pdf'),
            new File(['x'], 'b.txt', { type: 'text/plain' }),
          ],
        },
      })
    })

    // The PDF was uploaded and listed…
    await screen.findByText('a.pdf')
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/admin/intake',
      expect.anything(),
    )
    // …AND the non-PDF skip warning survived the upload's state resets.
    expect(screen.getByText(/Skipped non-PDF/i)).toBeInTheDocument()
    expect(screen.getByText(/b\.txt/)).toBeInTheDocument()
  })
})

describe('UploadPage — polling + likely-duplicate', () => {
  beforeEach(() => jest.useFakeTimers())
  afterEach(() => jest.useRealTimers())

  const dropOne = async (name: string) => {
    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, { dataTransfer: { files: [pdf(name)] } })
    })
  }

  it('flips an entry to its StatusChip + editor link when the doc registers', async () => {
    let registered = false
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['doc.pdf'] }),
        })
      // documents poll
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            ok: true,
            items: registered
              ? [
                  {
                    id: 'doc-id-1',
                    externalId: 'doc',
                    title: 'Doc',
                    language: 'en',
                    status: 'processing',
                  },
                ]
              : [],
            total: registered ? 1 : 0,
          }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()
    await dropOne('doc.pdf')
    expect(screen.getByText('doc.pdf')).toBeInTheDocument()

    registered = true
    await act(async () => {
      await jest.advanceTimersByTimeAsync(POLL_INTERVAL_MS_TEST)
    })

    expect(screen.getByText('processing')).toBeInTheDocument() // StatusChip
    expect(screen.getByRole('link', { name: /open/i })).toHaveAttribute(
      'href',
      '/admin/documents/doc-id-1',
    )
  })

  it('does NOT exact-match on an ILIKE substring near-miss', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['doc.pdf'] }),
        })
      // search=doc returns a substring near-miss "doc-2023", not our stem
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            ok: true,
            items: [
              {
                id: 'x',
                externalId: 'doc-2023',
                title: 'X',
                language: 'en',
                status: 'searchable',
              },
            ],
          }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()
    await dropOne('doc.pdf')
    await act(async () => {
      await jest.advanceTimersByTimeAsync(POLL_INTERVAL_MS_TEST)
    })
    expect(screen.queryByText('searchable')).not.toBeInTheDocument()
    expect(screen.getByText(/waiting to register/i)).toBeInTheDocument()
  })

  it('infers "likely duplicate" only after 90s with zero backlog', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk) // backlog 0
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['dup.pdf'] }),
        })
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()
    await dropOne('dup.pdf')

    // At 60s: not yet flagged.
    await act(async () => {
      await jest.advanceTimersByTimeAsync(60000)
    })
    expect(screen.queryByText(/likely duplicate/i)).not.toBeInTheDocument()

    // Past 90s: flagged, and polling stops (interval cleared).
    await act(async () => {
      await jest.advanceTimersByTimeAsync(40000)
    })
    expect(screen.getByText(/likely duplicate/i)).toBeInTheDocument()

    // All entries are terminal now — advancing further must trigger NO
    // additional fetches (the shared interval is actually cleared).
    const callsAtTerminal = fetchMock.mock.calls.length
    await act(async () => {
      await jest.advanceTimersByTimeAsync(POLL_INTERVAL_MS_TEST * 4)
    })
    expect(fetchMock.mock.calls.length).toBe(callsAtTerminal)
  })

  // The worker records WHAT a skipped upload duplicated in audit_log; the page
  // resolves it so the user can open the match instead of hunting for it.
  it('links to the duplicated document when the dedup record resolves', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['dup.pdf'] }),
        })
      if (url.startsWith('/api/admin/intake/duplicate'))
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              ok: true,
              duplicate: {
                externalId: 'existing-doc',
                docId: 'doc-id-9',
                title: 'An Existing Report',
              },
            }),
        })
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()
    await dropOne('dup.pdf')
    await act(async () => {
      await jest.advanceTimersByTimeAsync(100000)
    })

    // Looked up by the filename as written to intake/, not the stem.
    expect(
      fetchMock.mock.calls.some((c) =>
        String(c[0]).includes('filename=dup.pdf'),
      ),
    ).toBe(true)

    const link = screen.getByRole('link', { name: /An Existing Report/ })
    expect(link).toHaveAttribute('href', '/admin/documents/doc-id-9')
    // New tab: the uploads list is in-memory and navigating away loses it.
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'))
    expect(screen.getByText(/duplicate of/i)).toBeInTheDocument()
  })

  it('keeps the hedged label when no dedup record is found', async () => {
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk)
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: ['dup.pdf'] }),
        })
      if (url.startsWith('/api/admin/intake/duplicate'))
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, duplicate: null }),
        })
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()
    await dropOne('dup.pdf')
    await act(async () => {
      await jest.advanceTimersByTimeAsync(100000)
    })

    expect(screen.getByText(/likely duplicate/i)).toBeInTheDocument()
    expect(screen.queryByText(/duplicate of/i)).not.toBeInTheDocument()
  })

  it('re-arms polling when a new batch arrives after all entries are terminal', async () => {
    let uploadName = 'dup1.pdf'
    const fetchMock = jest.fn((url: string) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(healthOk) // backlog 0
      if (url === '/api/admin/intake')
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [uploadName] }),
        })
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [] }),
      })
    })
    global.fetch = fetchMock as any
    renderPage()

    // First batch runs to terminal (likely duplicate) and the interval clears.
    await dropOne('dup1.pdf')
    await act(async () => {
      await jest.advanceTimersByTimeAsync(100000)
    })
    expect(screen.getByText(/likely duplicate/i)).toBeInTheDocument()
    const callsAtTerminal = fetchMock.mock.calls.length
    await act(async () => {
      await jest.advanceTimersByTimeAsync(POLL_INTERVAL_MS_TEST * 3)
    })
    expect(fetchMock.mock.calls.length).toBe(callsAtTerminal)

    // Second batch: the shared interval must re-arm and poll the new entry.
    uploadName = 'dup2.pdf'
    await dropOne('dup2.pdf')
    await act(async () => {
      await jest.advanceTimersByTimeAsync(POLL_INTERVAL_MS_TEST)
    })
    const polledDup2 = fetchMock.mock.calls.some((c) =>
      String(c[0]).includes('search=dup2'),
    )
    expect(polledDup2).toBe(true)
  })
})

describe('UploadPage — nightly parse', () => {
  function uploadMock(health = healthOk) {
    return jest.fn((url: string, init?: any) => {
      if (url === '/api/admin/worker-health') return Promise.resolve(health)
      if (url === '/api/admin/intake') {
        const file = (init.body as FormData).get('files') as File
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, uploaded: [file.name] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ ok: true, items: [], total: 0 }),
      })
    })
  }

  it('explains the nightly default and sends parseMode only when Parse now is ticked', async () => {
    const fetchMock = uploadMock()
    global.fetch = fetchMock as any
    renderPage()
    expect(
      screen.getByText(
        /parsed in the nightly batch \(midnight US Eastern\) at half the cost/,
      ),
    ).toBeInTheDocument()
    const zone = screen.getByLabelText(
      'Drop PDFs here or click to choose files',
    )
    await act(async () => {
      fireEvent.drop(zone, { dataTransfer: { files: [pdf('a.pdf')] } })
    })
    fireEvent.click(screen.getByLabelText('Parse now (full price)'))
    await act(async () => {
      fireEvent.drop(zone, { dataTransfer: { files: [pdf('b.pdf')] } })
    })
    const posts = fetchMock.mock.calls.filter(
      (c) => c[0] === '/api/admin/intake',
    )
    expect((posts[0][1].body as FormData).get('parseMode')).toBeNull()
    expect((posts[1][1].body as FormData).get('parseMode')).toBe('immediate')
  })

  it('shows jobs waiting for the nightly batch', async () => {
    const waiting = {
      ok: true,
      json: () =>
        Promise.resolve({
          ok: true,
          health: {
            queueDepth: 0,
            waitingForBatch: 4,
            lastProcessedAt: null,
            intakeBacklog: 0,
            status: 'waiting',
          },
        }),
    }
    global.fetch = uploadMock(waiting as any) as any
    renderPage()
    expect(
      await screen.findByText(
        /waiting for the nightly parse batch \(midnight US Eastern\)/,
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText(/Waiting for tonight's batch: 4/),
    ).toBeInTheDocument()
  })
})
