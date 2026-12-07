import { adminFetch, AdminApiError } from '@/app/admin/lib/api'

const originalFetch = global.fetch

afterEach(() => {
  global.fetch = originalFetch
  jest.restoreAllMocks()
})

describe('adminFetch error contract', () => {
  it('throws AdminApiError carrying the HTTP status on 409', async () => {
    global.fetch = jest.fn(() =>
      Promise.resolve({
        ok: false,
        status: 409,
        json: () => Promise.resolve({ ok: false, error: 'pair conflict' }),
      }),
    ) as any

    const err: AdminApiError = await adminFetch('/api/admin/relations/rel-1', {
      method: 'PATCH',
      body: JSON.stringify({ action: 'confirm' }),
    }).then(
      () => {
        throw new Error('expected rejection')
      },
      (e) => e,
    )
    expect(err).toBeInstanceOf(AdminApiError)
    expect(err.status).toBe(409)
    expect(err.message).toBe('pair conflict')
  })

  it('throws AdminApiError for ok:false bodies even with status 200', async () => {
    global.fetch = jest.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: false, error: 'bad' }),
      }),
    ) as any

    const err: AdminApiError = await adminFetch('/api/admin/relations').then(
      () => {
        throw new Error('expected rejection')
      },
      (e) => e,
    )
    expect(err).toBeInstanceOf(AdminApiError)
    expect(err.status).toBe(200)
    expect(err.message).toBe('bad')
  })

  it('returns the body on success', async () => {
    global.fetch = jest.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, relations: [1, 2] }),
      }),
    ) as any

    await expect(adminFetch('/api/admin/relations')).resolves.toEqual({
      ok: true,
      relations: [1, 2],
    })
  })

  it('forwards headers and RequestInit signal to fetch', async () => {
    const fetchMock = jest.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true }),
      }),
    )
    global.fetch = fetchMock as any
    const controller = new AbortController()
    await adminFetch('/api/admin/relations', {
      method: 'POST',
      body: '{}',
      signal: controller.signal,
    })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/admin/relations',
      expect.objectContaining({
        signal: controller.signal,
        headers: expect.objectContaining({
          'Content-Type': 'application/json',
        }),
      }),
    )
  })
})
