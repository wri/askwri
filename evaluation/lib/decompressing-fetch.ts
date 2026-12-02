/**
 * Node's fetch is inconsistent across 24.22.x patch versions about whether it
 * decodes a compressed body: 24.22.2 hands back the raw gzip bytes, 24.22.1
 * decodes them but leaves `content-encoding: gzip` on the headers. Either way
 * `res.json()` throws on a valid response — `Unexpected token '\u001f'` in the
 * first case, `incorrect header check` if you blindly gunzip in the second.
 *
 * Import this module for its side effect once per entry script: it decodes when
 * the bytes really are compressed and passes them through when they are not.
 */

import { brotliDecompressSync, gunzipSync, inflateSync } from 'node:zlib'

const GZIP_MAGIC = [0x1f, 0x8b]

function decode(raw: Buffer, encoding: string): Buffer {
  const looksGzip = raw[0] === GZIP_MAGIC[0] && raw[1] === GZIP_MAGIC[1]
  try {
    if (encoding.includes('br')) return brotliDecompressSync(raw)
    if (encoding.includes('gzip') && looksGzip) return gunzipSync(raw)
    if (encoding.includes('deflate')) return inflateSync(raw)
  } catch {
    // Already decoded upstream; the header is stale. Fall through to raw.
  }
  return raw
}

const realFetch: typeof fetch = globalThis.fetch

globalThis.fetch = (async (input: any, init?: any) => {
  const res = await realFetch(input, init)
  const encoding = (res.headers.get('content-encoding') || '').toLowerCase()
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
}) as typeof fetch
