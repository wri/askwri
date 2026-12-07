/** @jest-environment node */
import { randomUUID } from 'crypto'
import { NextRequest } from 'next/server'
import { AppDataSource } from '@/db/data-source'
import { GET, POST } from '@/app/api/admin/relations/route'
import { PATCH } from '@/app/api/admin/relations/[id]/route'

const hasDb = !!process.env.DATABASE_URL
const d = hasDb ? describe : describe.skip

// Per-test fixture convention (plan, Tasks 1-4): fresh documents per test with
// randomUUID external ids, independently seeded relations, every relation id
// tracked, and scoped cleanup — audit rows first, then relations, then documents.
const trackedDocIds: string[] = []
const trackedRelIds: string[] = []

async function createDoc(
  title: string,
  titleEn: string | null,
  language: string | null,
): Promise<{ id: string; externalId: string }> {
  const externalId = `relroutes_${randomUUID()}`
  const [row] = await AppDataSource.query(
    `INSERT INTO documents (external_id, s3_key, title, title_en, language, status)
     VALUES ($1, $2, $3, $4, $5, 'searchable') RETURNING id`,
    [externalId, `documents/${externalId}.pdf`, title, titleEn, language],
  )
  trackedDocIds.push(row.id)
  return { id: row.id, externalId }
}

async function seedRelation(
  translationId: string,
  originalId: string,
  status: 'suggested' | 'confirmed' | 'rejected',
  source: 'system' | 'human' = 'system',
): Promise<string> {
  const [row] = await AppDataSource.query(
    `INSERT INTO document_relations
       (document_id, related_document_id, source, status, confidence, signals)
     VALUES ($1, $2, $3, $4, 0.98, $5) RETURNING id`,
    [
      translationId,
      originalId,
      source,
      status,
      JSON.stringify({ title_similarity: 0.98 }),
    ],
  )
  trackedRelIds.push(row.id)
  return row.id
}

interface AuditRow {
  before: Record<string, unknown>
  after: Record<string, unknown>
  source: string
  entity_id: string
  action: string
}

async function raw(id: string): Promise<Record<string, unknown>> {
  const rows = await AppDataSource.query(
    `SELECT id, document_id, related_document_id, relation_type, status, source,
            confidence::float AS confidence, signals, created_at, reviewed_by, reviewed_at
       FROM document_relations WHERE id = $1`,
    [id],
  )
  const r = rows[0]
  return {
    id: r.id,
    document_id: r.document_id,
    related_document_id: r.related_document_id,
    relation_type: r.relation_type,
    status: r.status,
    source: r.source,
    confidence: r.confidence ?? null,
    signals: r.signals ?? {},
    created_at: new Date(r.created_at).toISOString(),
    reviewed_by: r.reviewed_by ?? null,
    reviewed_at: r.reviewed_at ? new Date(r.reviewed_at).toISOString() : null,
  }
}

async function audits(id: string): Promise<AuditRow[]> {
  const rows = await AppDataSource.query(
    `SELECT before, after, source, entity_id, action FROM audit_log
      WHERE entity_type = 'document_relation' AND entity_id = $1 ORDER BY id`,
    [id],
  )
  return rows as AuditRow[]
}

async function cleanupTracked() {
  if (trackedRelIds.length) {
    await AppDataSource.query(
      `DELETE FROM audit_log WHERE entity_type = 'document_relation' AND entity_id = ANY($1::uuid[])`,
      [trackedRelIds],
    )
    await AppDataSource.query(
      `DELETE FROM document_relations WHERE id = ANY($1::uuid[])`,
      [trackedRelIds],
    )
  }
  await AppDataSource.query(
    `DELETE FROM document_relations
      WHERE document_id = ANY($1::uuid[]) OR related_document_id = ANY($1::uuid[])`,
    [trackedDocIds],
  )
  await AppDataSource.query(
    `DELETE FROM documents WHERE id = ANY($1::uuid[])`,
    [trackedDocIds],
  )
  trackedDocIds.length = 0
  trackedRelIds.length = 0
}

const ALREADY_CONFIRMED =
  "This translation already has a confirmed original. Open the translation's document page to review its Relations panel."
const PAIR_EXISTS =
  "A relation for this pair already exists. Review it in this document's Relations panel."
const INVALID_STATE =
  "This action is no longer available for the pair's current status. Refresh relations and try again."

async function expectUnchanged(id: string, before: Record<string, unknown>) {
  expect(await raw(id)).toEqual(before)
  expect(await audits(id)).toEqual([])
}

d('admin relations routes', () => {
  let A: string
  let B: string
  let C: string
  let D: string
  let E: string
  let F: string
  let savedToken: string | undefined

  beforeAll(async () => {
    savedToken = process.env.ADMIN_API_TOKEN
    process.env.ADMIN_API_TOKEN = 'test-admin-token'
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
  })

  beforeEach(async () => {
    trackedDocIds.length = 0
    trackedRelIds.length = 0
    ;[A, B, C, D, E, F] = [
      await createDoc('Routes A', 'Routes A EN', 'en'),
      await createDoc('Routes B', null, null),
      await createDoc('Routes C', null, 'fr'),
      await createDoc('Routes D', null, 'de'),
      await createDoc('Routes E', null, 'es'),
      await createDoc('Routes F', null, 'pt'),
    ].map((doc) => doc.id)
  })

  afterEach(cleanupTracked)

  afterAll(async () => {
    process.env.ADMIN_API_TOKEN = savedToken
    await AppDataSource.destroy()
  })

  function authHeaders() {
    return { authorization: 'Bearer test-admin-token' }
  }

  function getReq(query: string, auth = true) {
    return new NextRequest(`http://localhost/api/admin/relations${query}`, {
      method: 'GET',
      headers: auth ? authHeaders() : {},
    })
  }

  function patchReq(id: string, action: string, auth = true) {
    const req = new NextRequest(`http://localhost/api/admin/relations/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ action }),
      headers: auth ? authHeaders() : {},
    })
    return { req, params: Promise.resolve({ id }) }
  }

  function postReq(body: object, auth = true) {
    return new NextRequest('http://localhost/api/admin/relations', {
      method: 'POST',
      body: JSON.stringify(body),
      headers: auth ? authHeaders() : {},
    })
  }

  it('GET returns the seeded suggestion (status-only global semantics)', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const res = await GET(getReq('?status=suggested'))
    expect(res.status).toBe(200)
    const body = await res.json()
    expect(body.ok).toBe(true)
    const row = body.relations.find((r: any) => r.id === ab)
    expect(row.documentId).toBe(A)
    expect(row.translation.externalId).toBeTruthy()
    expect(row.original.externalId).toBeTruthy()
  })

  it('GET intersects both endpoint positions and status', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const ca = await seedRelation(C, A, 'rejected')
    const ad = await seedRelation(A, D, 'confirmed')
    await seedRelation(E, F, 'suggested')

    const both = await GET(getReq(`?docId=${A}`))
    expect(both.status).toBe(200)
    const bothBody = await both.json()
    expect(bothBody.relations.map((r: any) => r.id).sort()).toEqual(
      [ab, ca, ad].sort(),
    )

    const intersected = await GET(getReq(`?docId=${A}&status=suggested`))
    const intersectedBody = await intersected.json()
    expect(intersectedBody.relations.map((r: any) => r.id)).toEqual([ab])

    const empty = await GET(
      getReq('?docId=00000000-0000-4000-8000-000000000000'),
    )
    expect(empty.status).toBe(200)
    expect((await empty.json()).relations).toEqual([])

    const global = await GET(getReq(''))
    expect((await global.json()).relations.map((r: any) => r.id)).toEqual(
      expect.arrayContaining([ab, ca, ad]),
    )
  })

  it.each<[string, string]>([
    ['empty docId', '?docId='],
    ['malformed docId', '?docId=nope'],
    ['whitespace docId', `?docId=${encodeURIComponent('  ')}`],
    ['sql-like docId', `?docId=${encodeURIComponent("'--")}`],
    ['empty status', '?status='],
    ['unknown status', '?status=unknown'],
    ['uppercase status', '?status=CONFIRMED'],
  ])(
    'rejects empty malformed and repeated filters (%s)',
    async (_label, query) => {
      const isDocId = query.includes('docId')
      const res = await GET(getReq(query))
      expect(res.status).toBe(400)
      const body = await res.json()
      expect(body.ok).toBe(false)
      expect(body.error).toBe(
        isDocId
          ? 'docId must be a UUID'
          : 'status must be suggested|confirmed|rejected',
      )
    },
  )

  it.each<[string, string]>([
    ['repeated docId', `?docId=${A}&docId=${B}`],
    ['repeated status', '?status=suggested&status=confirmed'],
    ['repeated empty status', '?status=&status=suggested'],
  ])(
    'rejects empty malformed and repeated filters (%s)',
    async (_label, query) => {
      const res = await GET(getReq(query))
      expect(res.status).toBe(400)
      const body = await res.json()
      expect(body.error).toBe(
        'docId and status must each be supplied at most once',
      )
    },
  )

  it('rejects empty malformed and repeated filters (docId reported first)', async () => {
    const res = await GET(getReq('?docId=&status='))
    expect(res.status).toBe(400)
    expect((await res.json()).error).toBe('docId must be a UUID')
  })

  it('auth is checked before filters and mutations', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const before = await raw(ab)

    const unauthGet = await GET(getReq('?docId=nope', false))
    expect(unauthGet.status).toBe(401)
    expect((await unauthGet.json()).error).toBe('unauthorized')

    const unauthPost = await POST(
      postReq({ translationDocId: A, originalDocId: B }, false),
    )
    expect(unauthPost.status).toBe(401)
    expect((await unauthPost.json()).error).toBe('unauthorized')

    const unauthPatch = await PATCH(
      patchReq(ab, 'confirm', false).req,
      patchReq(ab, 'confirm', false).params,
    )
    expect(unauthPatch.status).toBe(401)

    await expectUnchanged(ab, before)
  })

  it('PATCH confirm returns the confirmed row', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const { req, params } = patchReq(ab, 'confirm')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(200)
    const body = await res.json()
    expect(body.ok).toBe(true)
    expect(body.relation.status).toBe('confirmed')
    expect(body.relation.reviewedBy).toBe('api-token')
  })

  it('PATCH restores and flips rejected without changing provenance', async () => {
    const ab = await seedRelation(A, B, 'rejected')
    const flipCall = patchReq(ab, 'flip')
    const flip = await PATCH(flipCall.req, { params: flipCall.params })
    expect(flip.status).toBe(200)
    const flipped = (await flip.json()).relation
    expect(flipped.id).toBe(ab)
    expect(flipped.status).toBe('rejected')
    expect(flipped.documentId).toBe(B)
    expect(flipped.relatedDocumentId).toBe(A)
    expect(flipped.source).toBe('system')
    expect(flipped.confidence).toBe(0.98)
    expect(flipped.signals).toEqual({ title_similarity: 0.98 })

    const restoreCall = patchReq(ab, 'confirm')
    const restore = await PATCH(restoreCall.req, { params: restoreCall.params })
    expect(restore.status).toBe(200)
    const restored = (await restore.json()).relation
    expect(restored.id).toBe(ab)
    expect(restored.status).toBe('confirmed')
    expect(restored.documentId).toBe(B)
    expect(restored.relatedDocumentId).toBe(A)
    expect(restored.source).toBe('system')
    expect(restored.reviewedBy).toBe('api-token')
  })

  it.each<[string, 'suggested' | 'confirmed' | 'rejected', string]>([
    ['confirmed confirm', 'confirmed', 'confirm'],
    ['confirmed reject', 'confirmed', 'reject'],
    ['rejected reject', 'rejected', 'reject'],
    ['rejected unlink', 'rejected', 'unlink'],
    ['suggested unlink', 'suggested', 'unlink'],
  ])('PATCH rejects stale actions (%s)', async (_label, seedStatus, action) => {
    const ab = await seedRelation(A, B, seedStatus)
    const before = await raw(ab)
    const { req, params } = patchReq(ab, action)
    const res = await PATCH(req, { params })
    expect(res.status).toBe(409)
    const body = await res.json()
    expect(body.ok).toBe(false)
    expect(body.error).toBe(INVALID_STATE)
    await expectUnchanged(ab, before)
  })

  it('PATCH bad action returns 400', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const { req, params } = patchReq(ab, 'bogus')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(400)
  })

  it('PATCH unknown uuid returns 404', async () => {
    const unknown = '00000000-0000-4000-8000-000000000000'
    const { req, params } = patchReq(unknown, 'confirm')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(404)
  })

  it('POST creates a confirmed manual link', async () => {
    const res = await POST(postReq({ translationDocId: A, originalDocId: B }))
    expect(res.status).toBe(200)
    const body = await res.json()
    expect(body.ok).toBe(true)
    expect(body.relation.status).toBe('confirmed')
    expect(body.relation.source).toBe('human')
    expect(body.relation.documentId).toBe(A)
    expect(body.relation.relatedDocumentId).toBe(B)
    trackedRelIds.push(body.relation.id)
  })

  it('POST revives a rejected pair in the requested reverse direction', async () => {
    const ab = await seedRelation(A, B, 'rejected')
    const res = await POST(postReq({ translationDocId: B, originalDocId: A }))
    expect(res.status).toBe(200)
    const body = await res.json()
    expect(body.ok).toBe(true)
    expect(body.relation.id).toBe(ab)
    expect(body.relation.status).toBe('confirmed')
    expect(body.relation.source).toBe('human')
    expect(body.relation.documentId).toBe(B)
    expect(body.relation.relatedDocumentId).toBe(A)
  })

  it('routes preserve uniqueness conflict responses (PATCH confirm)', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    await seedRelation(A, C, 'confirmed', 'human')
    const before = await raw(ab)
    const { req, params } = patchReq(ab, 'confirm')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(ALREADY_CONFIRMED)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (PATCH restore)', async () => {
    const ab = await seedRelation(A, B, 'rejected')
    await seedRelation(A, C, 'confirmed', 'human')
    const before = await raw(ab)
    const { req, params } = patchReq(ab, 'confirm')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(ALREADY_CONFIRMED)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (PATCH confirmed flip)', async () => {
    const ab = await seedRelation(A, B, 'confirmed', 'human')
    await seedRelation(B, C, 'confirmed', 'human')
    const before = await raw(ab)
    const { req, params } = patchReq(ab, 'flip')
    const res = await PATCH(req, { params })
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(ALREADY_CONFIRMED)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (POST suggested duplicate)', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const before = await raw(ab)
    const res = await POST(postReq({ translationDocId: A, originalDocId: B }))
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(PAIR_EXISTS)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (POST confirmed duplicate)', async () => {
    const ab = await seedRelation(A, B, 'confirmed', 'human')
    const before = await raw(ab)
    const res = await POST(postReq({ translationDocId: A, originalDocId: B }))
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(PAIR_EXISTS)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (POST reverse duplicate)', async () => {
    const ab = await seedRelation(A, B, 'suggested')
    const before = await raw(ab)
    const res = await POST(postReq({ translationDocId: B, originalDocId: A }))
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(PAIR_EXISTS)
    await expectUnchanged(ab, before)
  })

  it('routes preserve uniqueness conflict responses (POST revival against confirmed index)', async () => {
    const ab = await seedRelation(A, B, 'rejected')
    await seedRelation(B, C, 'confirmed', 'human')
    const before = await raw(ab)
    const res = await POST(postReq({ translationDocId: B, originalDocId: A }))
    expect(res.status).toBe(409)
    expect((await res.json()).error).toBe(ALREADY_CONFIRMED)
    await expectUnchanged(ab, before)
  })
})
