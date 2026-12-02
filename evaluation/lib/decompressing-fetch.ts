/**
 * Node 24's fetch hands back gzip bodies still compressed, so a perfectly
 * valid JSON response fails with `Unexpected token '', "�..."` — the
 * qa gateway gzips /api/catalog and every eval that reads it dies on a bogus
 * parse error. Import this module for its side effect once per entry script
 * and every `res.json()` works without touching the call site.
 */

import { brotliDecompressSync, gunzipSync, inflateSync } from 'node:zlib'

type Fetch = typeof fetch

function decode(raw: Buffer, encoding: string): Buffer {
  if (encoding.includes('br')) return brotliDecompressSync(raw)
  if (encoding.includes('gzip')) return gunzipSync(raw)
  if (encoding.includes('deflate')) return inflateSync(raw)
  return raw
}

const realFetch: Fetch = globalThis.fetch

globalThis.fetch = (async (input: any, init?: any) => {
  const res = await realFetch(input, init)
  const encoding = (res.headers.get('content-encoding') || '').toLowerCase()
  // Only responses that claim an encoding are touched; everything else keeps
  // the untouched streaming body.
  if (!/gzip|deflate|br/.test(encoding)) return res
  const headers = new Headers(res.headers)
  headers.delete('content-encoding')
  headers.delete('content-length')
  const body = decode(Buffer.from(await res.arrayBuffer()), encoding)
  return new Response(body, {
    status: res.status,
    statusText: res.statusText,
    headers,
  })
}) as Fetch
