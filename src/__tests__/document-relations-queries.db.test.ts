/** @jest-environment node */
import { randomUUID } from 'crypto'
import { AppDataSource } from '@/db/data-source'
import {
  listRelations,
  reviewRelation,
  unlinkRelation,
  createManualRelation,
} from '@/db/queries/documentRelations'

const hasDb = !!process.env.DATABASE_URL
const d = hasDb ? describe : describe.skip

d('documentRelations queries', () => {
  const ext = `docrelq_test_${Date.now()}`
  let docA: string
  let docB: string
  let relId: string | null = null

  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
    const rows = await AppDataSource.query(
      `INSERT INTO documents (external_id, s3_key, title, status) VALUES
       ($1, $2, 'Rel Query A', 'searchable'),
       ($3, $4, 'Rel Query B', 'searchable') RETURNING id`,
      [
        `${ext}_a`,
        `documents/${ext}_a.pdf`,
        `${ext}_b`,
        `documents/${ext}_b.pdf`,
      ],
    )
    docA = rows[0].id
    docB = rows[1].id
  })

  afterAll(async () => {
    if (relId) {
      await AppDataSource.query(
        `DELETE FROM audit_log WHERE entity_type = 'document_relation' AND entity_id = $1`,
        [relId],
      )
    }
    await AppDataSource.query(
      `DELETE FROM document_relations WHERE document_id IN ($1, $2) OR related_document_id IN ($1, $2)`,
      [docA, docB],
    )
    await AppDataSource.query(`DELETE FROM documents WHERE id IN ($1, $2)`, [
      docA,
      docB,
    ])
    await AppDataSource.destroy()
  })

  it('createManualRelation inserts a confirmed human edge', async () => {
    const rel = await createManualRelation(docA, docB, 'tester')
    relId = rel.id
    expect(rel.status).toBe('confirmed')
    expect(rel.source).toBe('human')
    expect(rel.original.externalId).toContain('_b')
  })

  it('listRelations filters by status and joins both docs', async () => {
    const confirmed = await listRelations('confirmed')
    expect(confirmed.some((r) => r.documentId === docA)).toBe(true)
  })

  it('flip swaps direction and stamps reviewer', async () => {
    const [row] = await AppDataSource.query(
      `SELECT id FROM document_relations WHERE document_id = $1`,
      [docA],
    )
    const flipped = await reviewRelation(row.id, 'flip', 'tester')
    expect(flipped!.documentId).toBe(docB)
    expect(flipped!.relatedDocumentId).toBe(docA)
    expect(flipped!.reviewedBy).toBe('tester')
  })

  it('unlink turns confirmed into rejected', async () => {
    const [row] = await AppDataSource.query(
      `SELECT id FROM document_relations WHERE related_document_id = $1`,
      [docA],
    )
    const rel = await unlinkRelation(row.id, 'tester')
    expect(rel!.status).toBe('rejected')
  })

  it('review writes an audit row', async () => {
    const rows = await AppDataSource.query(
      `SELECT count(*)::int AS n FROM audit_log
       WHERE entity_type = 'document_relation' AND action = 'relation_review'`,
    )
    expect(rows[0].n).toBeGreaterThanOrEqual(2)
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

  afterEach(async () => {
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
  })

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
