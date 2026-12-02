/** @jest-environment node */

import { gzipSync } from 'node:zlib'

describe('decompressing fetch', () => {
  const realFetch = globalThis.fetch

  afterEach(() => {
    globalThis.fetch = realFetch
    jest.resetModules()
  })

  async function withBody(
    body: Buffer | string,
    headers: Record<string, string>,
  ) {
    globalThis.fetch = (async () =>
      new Response(body as any, {
        status: 200,
        headers,
      })) as unknown as typeof fetch
    await import('./decompressing-fetch')
    return fetch('https://qa.askwri-app.org/api/catalog')
  }

  it('decodes a gzip body that is really gzipped (Node 24.22.2)', async () => {
    const payload = { items: [{ id: 'doc-1', title: 'Water' }] }
    const res = await withBody(gzipSync(Buffer.from(JSON.stringify(payload))), {
      'content-encoding': 'gzip',
      'content-type': 'application/json',
    })

    expect(res.headers.get('content-encoding')).toBeNull()
    await expect(res.json()).resolves.toEqual(payload)
  })

  it('passes through a body the runtime already decoded (Node 24.22.1)', async () => {
    const payload = { items: [{ id: 'doc-1' }] }
    const res = await withBody(JSON.stringify(payload), {
      'content-encoding': 'gzip',
      'content-type': 'application/json',
    })

    await expect(res.json()).resolves.toEqual(payload)
  })

  it('leaves an uncompressed response alone', async () => {
    const payload = { ok: true }
    const res = await withBody(JSON.stringify(payload), {
      'content-type': 'application/json',
    })

    await expect(res.json()).resolves.toEqual(payload)
  })
})
