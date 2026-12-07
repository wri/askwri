/** @jest-environment node */
import { randomUUID } from 'crypto'
import { EntityManager } from 'typeorm'
import { AppDataSource } from '@/db/data-source'
import {
  listRelations,
  reviewRelation,
  unlinkRelation,
  createManualRelation,
} from '@/db/queries/documentRelations'
import type { RelationRow } from '@/db/queries/documentRelations'

const hasDb = !!process.env.DATABASE_URL
const d = hasDb ? describe : describe.skip

d('documentRelations queries', () => {
  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
  })

  beforeEach(() => {
    trackedRelIds.length = 0
  })

  afterEach(cleanupTracked)

  afterAll(async () => {
    await AppDataSource.destroy()
  })

  it('createManualRelation inserts a confirmed human edge', async () => {
    const a = await createDoc('Doc A', null, 'en')
    const b = await createDoc('Doc B', null, 'es')
    const rel = await createManualRelation(a.id, b.id, 'tester')
    expect(rel.status).toBe('confirmed')
    expect(rel.source).toBe('human')
    expect(rel.original.externalId).toBe(b.externalId)
  })

  it('listRelations filters by status and joins both docs', async () => {
    const a = await createDoc('Doc A', null, 'en')
    const b = await createDoc('Doc B', null, 'es')
    await seedRelation(a.id, b.id, 'confirmed', 'human')
    const confirmed = await listRelations('confirmed')
    expect(confirmed.some((r) => r.documentId === a.id)).toBe(true)
  })
})

d('documentRelations conflict cases (issue #325 review fix)', () => {
  // The partial unique index UQ_document_relations_confirmed (one confirmed
  // translation_of per document_id) and the undirected UQ_document_relations_pair
  // can reject a confirm/flip/manual-create. Those DB errors must surface as a
  // typed {conflict: true, reason} — not an unhandled 500.
  const ext = `docrelconf_test_${Date.now()}`
  let docA: string
  let docB: string
  let docC: string
  const createdRelIds: string[] = []

  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
    const rows = await AppDataSource.query(
      `INSERT INTO documents (external_id, s3_key, title, status) VALUES
         ($1, $2, 'Conf A', 'searchable'),
         ($3, $4, 'Conf B', 'searchable'),
         ($5, $6, 'Conf C', 'searchable') RETURNING id`,
      [
        `${ext}_a`,
        `documents/${ext}_a.pdf`,
        `${ext}_b`,
        `documents/${ext}_b.pdf`,
        `${ext}_c`,
        `documents/${ext}_c.pdf`,
      ],
    )
    docA = rows[0].id
    docB = rows[1].id
    docC = rows[2].id
  })

  // Each test inserts its own relation rows on the shared docs; clean the
  // slate between tests so the undirected pair index doesn't block a re-insert
  // of the same pair by the next test. (afterAll handles the final teardown.)
  beforeEach(async () => {
    await AppDataSource.query(
      `DELETE FROM document_relations WHERE document_id IN ($1, $2, $3) OR related_document_id IN ($1, $2, $3)`,
      [docA, docB, docC],
    )
  })

  afterAll(async () => {
    if (createdRelIds.length) {
      await AppDataSource.query(
        `DELETE FROM audit_log WHERE entity_type = 'document_relation' AND entity_id = ANY($1::uuid[])`,
        [createdRelIds],
      )
    }
    await AppDataSource.query(
      `DELETE FROM document_relations WHERE document_id IN ($1, $2, $3) OR related_document_id IN ($1, $2, $3)`,
      [docA, docB, docC],
    )
    await AppDataSource.query(
      `DELETE FROM documents WHERE id IN ($1, $2, $3)`,
      [docA, docB, docC],
    )
    await AppDataSource.destroy()
  })

  it('confirming a second confirmed edge for the same translation returns a conflict', async () => {
    // A->B suggested; A->C already confirmed. Confirming A->B would give A two
    // confirmed translation_of edges.
    const [ab] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'system', 'suggested', '{}') RETURNING id`,
      [docA, docB],
    )
    createdRelIds.push(ab.id)
    await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'confirmed', '{}') RETURNING id`,
      [docA, docC],
    )
    createdRelIds.push(
      (
        await AppDataSource.query(
          `SELECT id FROM document_relations WHERE document_id = $1 AND related_document_id = $2`,
          [docA, docC],
        )
      )[0].id,
    )

    const res = await reviewRelation(ab.id, 'confirm', 'tester')
    expect(res).toEqual({ conflict: true, reason: 'already_confirmed' })
  })

  it('flipping a confirmed edge onto a doc that already has one returns a conflict', async () => {
    // Confirmed A->B (A translation of B) AND confirmed B->C (B translation of C).
    // Flipping A->B -> B->A makes B a translation of both A and C -> two confirmed
    // edges on document_id=B.
    const [ab] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'confirmed', '{}') RETURNING id`,
      [docA, docB],
    )
    createdRelIds.push(ab.id)
    const [bc] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'confirmed', '{}') RETURNING id`,
      [docB, docC],
    )
    createdRelIds.push(bc.id)

    const res = await reviewRelation(ab.id, 'flip', 'tester')
    expect(res).toEqual({ conflict: true, reason: 'already_confirmed' })
  })

  it('createManual for an existing pair returns a pair_exists conflict', async () => {
    // A->B suggested already; manual-create A->B confirmed hits the undirected
    // pair unique index.
    const [ab] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'system', 'suggested', '{}') RETURNING id`,
      [docA, docB],
    )
    createdRelIds.push(ab.id)

    const res = await createManualRelation(docA, docB, 'tester')
    expect(res).toEqual({ conflict: true, reason: 'pair_exists' })
  })

  it('createManual for a translation that already has a confirmed edge returns already_confirmed', async () => {
    // A->C confirmed; manual-create A->B confirmed -> A would have two confirmed
    // edges. (A,B) is a fresh pair, so the confirmed constraint fires, not the pair.
    const [ac] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'confirmed', '{}') RETURNING id`,
      [docA, docC],
    )
    createdRelIds.push(ac.id)

    const res = await createManualRelation(docA, docB, 'tester')
    expect(res).toEqual({ conflict: true, reason: 'already_confirmed' })
  })

  it('createManual revives a rejected pair in the requested orientation (unlink dead end)', async () => {
    // 2026-12-07: an admin unlinked a wrong-orientation manual pair; unlink is a
    // soft delete (status=rejected) that no queue view shows, and the undirected
    // pair index blocks re-creating the pair. A manual re-add must revive the
    // rejected row in the orientation the admin now chooses.
    const [ab] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'rejected', '{}') RETURNING id`,
      [docA, docB],
    )
    createdRelIds.push(ab.id)

    // Re-add with the orientation flipped — the correction she was trying to make.
    const rel = await createManualRelation(docB, docA, 'tester')
    if ('conflict' in rel) throw new Error('expected revive, got ' + rel.reason)
    expect(rel.id).toBe(ab.id) // revived the same row, not a new one
    expect(rel.documentId).toBe(docB)
    expect(rel.relatedDocumentId).toBe(docA)
    expect(rel.status).toBe('confirmed')
    expect(rel.source).toBe('human')
    expect(rel.reviewedBy).toBe('tester')
  })

  it('reviving a rejected pair onto a translation with another confirmed edge returns already_confirmed', async () => {
    // Rejected A->B exists; B already has a confirmed original (C). Reviving
    // the pair with B as the translation would give B two confirmed originals.
    await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'rejected', '{}')`,
      [docA, docB],
    )
    const [bc] = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status, signals)
       VALUES ($1, $2, 'human', 'confirmed', '{}') RETURNING id`,
      [docB, docC],
    )
    createdRelIds.push(bc.id)

    const res = await createManualRelation(docB, docA, 'tester')
    expect(res).toEqual({ conflict: true, reason: 'already_confirmed' })
  })
})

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
  const externalId = `docrelq_${randomUUID()}`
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
  createdAt?: string,
): Promise<string> {
  const [row] = await AppDataSource.query(
    `INSERT INTO document_relations
       (document_id, related_document_id, source, status, confidence, signals, created_at)
     VALUES ($1, $2, $3, $4, 0.98, $5, COALESCE($6::timestamptz, now()))
     RETURNING id`,
    [
      translationId,
      originalId,
      source,
      status,
      JSON.stringify({ title_similarity: 0.98 }),
      createdAt ?? null,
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

/** Raw relation row normalized to the snapshot contract: DB column names,
 * numeric confidence, ISO timestamp strings, nullable reviewed fields. */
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

/** Scoped audit rows for one relation, ordered by audit id. */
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

d('documentRelations listing (document filter)', () => {
  let A: string
  let B: string
  let C: string
  let D: string
  let E: string
  let F: string
  let extA: string
  let extB: string

  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
  })

  beforeEach(async () => {
    trackedRelIds.length = 0
    ;[A, B, C, D, E, F] = [
      await createDoc('Title A', 'Title A EN', 'en'),
      await createDoc('Title B', null, null),
      await createDoc('Title C', null, 'fr'),
      await createDoc('Title D', null, 'de'),
      await createDoc('Title E', null, 'es'),
      await createDoc('Title F', null, 'pt'),
    ].map((doc) => doc.id)
    extA = (
      await AppDataSource.query(
        `SELECT external_id FROM documents WHERE id = $1`,
        [A],
      )
    )[0].external_id
    extB = (
      await AppDataSource.query(
        `SELECT external_id FROM documents WHERE id = $1`,
        [B],
      )
    )[0].external_id
  })

  afterEach(cleanupTracked)

  afterAll(async () => {
    await AppDataSource.destroy()
  })

  it('lists every status from either endpoint without leaks', async () => {
    const ab = await seedRelation(
      A,
      B,
      'suggested',
      'system',
      '2026-12-07T10:00:00Z',
    )
    const ca = await seedRelation(
      C,
      A,
      'rejected',
      'system',
      '2026-12-07T10:00:00Z',
    )
    const ad = await seedRelation(
      A,
      D,
      'confirmed',
      'system',
      '2026-12-07T10:00:00Z',
    )
    await seedRelation(E, F, 'suggested', 'system', '2026-12-07T10:00:00Z')

    expect((await listRelations(undefined, A)).map((r) => r.id)).toEqual(
      [ab, ca, ad].sort().reverse(),
    )
    expect((await listRelations('confirmed')).map((r) => r.id)).toContain(ad)
    expect((await listRelations()).map((r) => r.id)).toEqual(
      expect.arrayContaining([ab, ca, ad]),
    )
    const row = (await listRelations('suggested', A))[0]
    expect(row.translation).toEqual({
      externalId: extA,
      title: 'Title A EN',
      language: 'en',
    })
    expect(row.original).toEqual({
      externalId: extB,
      title: 'Title B',
      language: null,
    })
    expect(row.createdAt).toBe('2026-12-07T10:00:00.000Z')
  })

  it('intersects status and returns an empty list', async () => {
    const ab = await seedRelation(
      A,
      B,
      'suggested',
      'system',
      '2026-12-07T10:00:00Z',
    )
    const ca = await seedRelation(
      C,
      A,
      'rejected',
      'system',
      '2026-12-07T10:00:00Z',
    )
    await seedRelation(A, D, 'confirmed', 'system', '2026-12-07T10:00:00Z')
    await seedRelation(E, F, 'suggested', 'system', '2026-12-07T10:00:00Z')

    expect((await listRelations('suggested', A)).map((r) => r.id)).toEqual([ab])
    expect((await listRelations('rejected', A)).map((r) => r.id)).toEqual([ca])
    expect(
      await listRelations(undefined, '00000000-0000-4000-8000-000000000000'),
    ).toEqual([])
  })

  it('orders by creation before id', async () => {
    const older = await seedRelation(
      A,
      B,
      'suggested',
      'system',
      '2026-12-07T10:00:00Z',
    )
    const newer = await seedRelation(
      C,
      A,
      'rejected',
      'system',
      '2026-12-07T10:00:01Z',
    )
    // Newest overall but not attached to A: must not leak into A's list.
    await seedRelation(E, F, 'suggested', 'system', '2026-12-07T10:00:02Z')

    expect((await listRelations(undefined, A)).map((r) => r.id)).toEqual([
      newer,
      older,
    ])
  })
})

d('documentRelations review transitions (atomic audit)', () => {
  type Action = 'confirm' | 'reject' | 'flip' | 'unlink'
  let A: string
  let B: string
  let C: string

  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
  })

  beforeEach(async () => {
    trackedDocIds.length = 0
    trackedRelIds.length = 0
    ;[A, B, C] = [
      await createDoc('Title A', null, 'en'),
      await createDoc('Title B', null, 'es'),
      await createDoc('Title C', null, 'fr'),
    ].map((doc) => doc.id)
  })

  afterEach(cleanupTracked)

  afterAll(async () => {
    await AppDataSource.destroy()
  })

  function seed(status: 'suggested' | 'confirmed' | 'rejected') {
    return seedRelation(A, B, status)
  }

  function act(id: string, action: Action, reviewer: string) {
    return action === 'unlink'
      ? unlinkRelation(id, reviewer)
      : reviewRelation(id, action as 'confirm' | 'reject' | 'flip', reviewer)
  }

  function expectRow(result: unknown): RelationRow {
    if (!result || typeof result !== 'object' || !('id' in result)) {
      throw new Error('expected a relation row, got ' + JSON.stringify(result))
    }
    if ('conflict' in result) {
      throw new Error('unexpected conflict ' + JSON.stringify(result))
    }
    return result as RelationRow
  }

  it.each<[string, Action, string, boolean]>([
    ['suggested', 'confirm', 'confirmed', false],
    ['suggested', 'reject', 'rejected', false],
    ['suggested', 'flip', 'suggested', true],
    ['confirmed', 'unlink', 'rejected', false],
    ['confirmed', 'flip', 'confirmed', true],
    ['rejected', 'confirm', 'confirmed', false],
    ['rejected', 'flip', 'rejected', true],
  ])(
    'review transition table: %s %s -> %s',
    async (seedStatus, action, expectedStatus, flips) => {
      const id = await seed(seedStatus as 'suggested')
      const before = await raw(id)
      const result = await act(id, action, 'reviewer-2')
      const row = expectRow(result)
      expect(row).toMatchObject({
        id,
        status: expectedStatus,
        documentId: flips ? B : A,
        relatedDocumentId: flips ? A : B,
        source: 'system',
        confidence: 0.98,
        signals: { title_similarity: 0.98 },
        reviewedBy: 'reviewer-2',
      })
      expect(row.reviewedAt).toEqual(expect.any(String))
      expect(row.createdAt).toBe(before.created_at)
      expect(await audits(id)).toEqual([
        expect.objectContaining({
          entity_id: id,
          action: 'relation_review',
          source: 'human',
          before: { ...before, reviewer: 'reviewer-2' },
          after: await raw(id),
        }),
      ])
    },
  )

  it('reject/unlink/restore keep one row and rejection memory', async () => {
    const id = await seed('suggested')
    const steps = [
      await act(id, 'reject', 'reviewer-2'),
      await act(id, 'flip', 'reviewer-2'),
      await act(id, 'confirm', 'reviewer-2'),
      await act(id, 'unlink', 'reviewer-2'),
    ]
    steps.forEach((r) => expect(expectRow(r).id).toBe(id))
    const last = expectRow(steps[3])
    expect(last.status).toBe('rejected')
    expect(last.documentId).toBe(B)
    expect(last.relatedDocumentId).toBe(A)
    expect(await audits(id)).toHaveLength(4)
    // The undirected pair index still reserves the pair: a fresh system
    // suggestion cannot be inserted while the rejected row persists.
    const insert = await AppDataSource.query(
      `INSERT INTO document_relations (document_id, related_document_id, source, status)
       VALUES ($1, $2, 'system', 'suggested') ON CONFLICT DO NOTHING RETURNING id`,
      [A, B],
    )
    expect(insert).toEqual([])
    const [row] = await AppDataSource.query(
      `SELECT status FROM document_relations WHERE id = $1`,
      [id],
    )
    expect(row.status).toBe('rejected')
  })

  it.each<[string, Action]>([
    ['confirmed', 'confirm'],
    ['confirmed', 'reject'],
    ['rejected', 'reject'],
    ['rejected', 'unlink'],
    ['suggested', 'unlink'],
  ])('invalid transitions have no audit: %s %s', async (seedStatus, action) => {
    const id = await seed(seedStatus as 'suggested')
    const before = await raw(id)
    const result = await act(id, action, 'reviewer-2')
    expect(result).toEqual({ conflict: true, reason: 'invalid_state' })
    expect(await raw(id)).toEqual(before)
    expect(await audits(id)).toEqual([])
  })

  it('invalid transitions have no audit: missing id returns null', async () => {
    const missing = randomUUID()
    expect(await reviewRelation(missing, 'confirm', 'reviewer-2')).toBeNull()
    expect(await unlinkRelation(missing, 'reviewer-2')).toBeNull()
  })

  it.each<[string, 'suggested' | 'rejected']>([
    ['suggested confirm against confirmed original', 'suggested'],
    ['rejected restore against confirmed original', 'rejected'],
  ])(
    'index conflicts preserve state and audits (%s)',
    async (_label, seedStatus) => {
      const ab = await seedRelation(A, B, seedStatus)
      await seedRelation(A, C, 'confirmed', 'human')
      const before = await raw(ab)
      const result = await reviewRelation(ab, 'confirm', 'reviewer-2')
      expect(result).toEqual({ conflict: true, reason: 'already_confirmed' })
      expect(await raw(ab)).toEqual(before)
      expect(await audits(ab)).toEqual([])
    },
  )

  it('index conflicts preserve state and audits (confirmed flip)', async () => {
    const ab = await seedRelation(A, B, 'confirmed', 'human')
    await seedRelation(B, C, 'confirmed', 'human')
    const before = await raw(ab)
    const result = await reviewRelation(ab, 'flip', 'reviewer-2')
    expect(result).toEqual({ conflict: true, reason: 'already_confirmed' })
    expect(await raw(ab)).toEqual(before)
    expect(await audits(ab)).toEqual([])
  })

  it('one original accepts multiple translations', async () => {
    const ac = await seedRelation(A, C, 'suggested')
    const bc = await seedRelation(B, C, 'suggested')
    const r1 = expectRow(await reviewRelation(ac, 'confirm', 'reviewer-2'))
    const r2 = expectRow(await reviewRelation(bc, 'confirm', 'reviewer-2'))
    expect([r1.status, r2.status]).toEqual(['confirmed', 'confirmed'])
    expect((await listRelations('confirmed')).map((r) => r.id)).toEqual(
      expect.arrayContaining([ac, bc]),
    )
  })

  it.each<[string, Action]>([
    ['suggested', 'confirm'],
    ['suggested', 'reject'],
    ['suggested', 'flip'],
    ['confirmed', 'unlink'],
    ['confirmed', 'flip'],
    ['rejected', 'confirm'],
    ['rejected', 'flip'],
  ])(
    'review and unlink roll back on audit failure: %s %s',
    async (seedStatus, action) => {
      const id = await seed(seedStatus as 'suggested')
      const before = await raw(id)
      const originalQuery = EntityManager.prototype.query
      const spy = jest
        .spyOn(EntityManager.prototype, 'query')
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        .mockImplementation(async function (this: any, sql: any, params?: any) {
          if (
            typeof sql === 'string' &&
            sql.includes('INSERT INTO audit_log')
          ) {
            throw new Error('audit unavailable')
          }
          return originalQuery.call(this, sql, params)
        })
      try {
        await expect(act(id, action, 'reviewer-2')).rejects.toThrow(
          'audit unavailable',
        )
      } finally {
        spy.mockRestore()
      }
      expect(await raw(id)).toEqual(before)
      expect(await audits(id)).toEqual([])
    },
  )

  it('serializes competing rejects against current state', async () => {
    const id = await seed('suggested')
    const runner = AppDataSource.createQueryRunner()
    await runner.connect()
    await runner.startTransaction()
    // Hold the row lock from a separate connection so both reviewRelation
    // calls must queue on the locking SELECT.
    await runner.query(
      `SELECT id FROM document_relations WHERE id = $1 FOR UPDATE`,
      [id],
    )
    const originalQuery = EntityManager.prototype.query
    let lockAttempts = 0
    let releaseBarrier!: () => void
    const barrier = new Promise<void>((resolve) => {
      releaseBarrier = resolve
    })
    const spy = jest
      .spyOn(EntityManager.prototype, 'query')
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      .mockImplementation(async function (this: any, sql: any, params?: any) {
        if (typeof sql === 'string' && sql.includes('FOR UPDATE')) {
          lockAttempts += 1
          if (lockAttempts >= 2) releaseBarrier()
        }
        return originalQuery.call(this, sql, params)
      })
    let timer: ReturnType<typeof setTimeout>
    try {
      const first = act(id, 'reject', 'reviewer-a')
      const second = act(id, 'reject', 'reviewer-b')
      await Promise.race([
        barrier,
        new Promise<never>((_, reject) => {
          timer = setTimeout(
            () =>
              reject(
                new Error(
                  'barrier timeout: both locking selects not attempted',
                ),
              ),
            5000,
          )
        }),
      ])
      clearTimeout(timer!)
      await runner.commitTransaction()
      const results = await Promise.all([first, second])
      const successes = results.filter(
        (r): r is RelationRow => !!r && !('conflict' in r),
      )
      const conflicts = results.filter((r) => !!r && 'conflict' in r)
      expect(successes).toHaveLength(1)
      expect(conflicts).toEqual([{ conflict: true, reason: 'invalid_state' }])
      const stored = (await audits(id))[0]
      expect(stored.before.status).toBe('suggested')
      expect(stored.after.status).toBe('rejected')
      const [row] = await AppDataSource.query(
        `SELECT reviewed_by, status FROM document_relations WHERE id = $1`,
        [id],
      )
      expect(row.status).toBe('rejected')
      expect(row.reviewed_by).toBe(successes[0].reviewedBy)
    } finally {
      spy.mockRestore()
      await runner.rollbackTransaction().catch(() => {})
      await runner.release().catch(() => {})
    }
  })
})
