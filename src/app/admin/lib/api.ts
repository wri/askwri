'use client'

/** Error thrown by adminFetch for HTTP/application failures. Carries the
 * response status so callers can react to specific codes (e.g. 409
 * conflicts) instead of parsing message text. */
export class AdminApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

export async function adminFetch<T = any>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  })
  if (res.status === 401) {
    window.location.href = `/admin/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}`
    throw new AdminApiError('unauthorized', res.status)
  }
  const body = await res.json().catch(() => ({}))
  if (!res.ok || body.ok === false) {
    throw new AdminApiError(body.error || `HTTP ${res.status}`, res.status)
  }
  return body
}
