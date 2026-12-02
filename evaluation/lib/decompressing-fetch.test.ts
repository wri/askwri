/** @jest-environment node */

import { gzipSync } from 'node:zlib'

describe('decompressing fetch', () => {
  const realFetch = globalThis.fetch

  afterEach(() => {
    globalThis.fetch = realFetch
    jest.resetModules()
  })

  it('parses a gzip body the way the qa gateway sends /api/catalog', async () => {
    const payload = { items: [{ id: 'doc-1', title: 'Water' }] }
    const gzipped = gzipSync(Buffer.from(JSON.stringify(payload)))
    globalThis.fetch = (async () =>
      new Response(gzipped, {
        status: 200,
        headers: {
          'content-encoding': 'gzip',
          'content-type': 'application/json',
        },
      })) as unknown as typeof fetch

    await import('./decompressing-fetch')
    const res = await fetch('https://qa.askwri-app.org/api/catalog')

    expect(res.headers.get('content-encoding')).toBeNull()
    await expect(res.json()).resolves.toEqual(payload)
  })

  it('leaves an uncompressed response alone', async () => {
    const payload = { ok: true }
    globalThis.fetch = (async () =>
      new Response(JSON.stringify(payload), {
        headers: { 'content-type': 'application/json' },
      })) as unknown as typeof fetch

    await import('./decompressing-fetch')
    const res = await fetch('https://qa.askwri-app.org/api/llamaindex')

    await expect(res.json()).resolves.toEqual(payload)
  })
})
