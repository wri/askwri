/** @jest-environment node */
import { AppDataSource } from '@/db/data-source'
import { getJudgePromoted, getReviewQueue } from '@/db/queries/reviewQueue'

const hasDb = !!process.env.DATABASE_URL
const d = hasDb ? describe : describe.skip

d('getReviewQueue (DB integration)', () => {
  const externalId = `review_test_${Date.now()}`
  let docId: string
  let tagId: string

  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
    const [row] = await AppDataSource.query(
      `INSERT INTO documents (external_id, s3_key, title, status, extraction_confidence)
       VALUES ($1, $2, 'Review Test Doc', 'needs_review', 0.42) RETURNING id`,
      [externalId, `documents/${externalId}.pdf`],
    )
    docId = row.id
    // Throwaway tag: don't depend on the tags table being populated.
    const [tagRow] = await AppDataSource.query(
      `INSERT INTO tags (facet, value_id, taxonomy_version)
       VALUES ('topic', $1, 'v1') RETURNING id`,
      [`__review_queue_test_${Date.now()}__`],
    )
    tagId = tagRow.id
    await AppDataSource.query(
      `INSERT INTO document_tags (document_id, tag_id, source, confidence, status)
       VALUES ($1, $2, 'llm', 0.55, 'suggested')`,
      [docId, tagId],
    )
  })

  afterAll(async () => {
    // Deleting the document cascades document_tags rows.
    await AppDataSource.query(`DELETE FROM documents WHERE id = $1`, [docId])
    await AppDataSource.query(`DELETE FROM tags WHERE id = $1`, [tagId])
    await AppDataSource.destroy()
  })

  it('lists the needs_review doc with its suggested-tag count', async () => {
    const items = await getReviewQueue()
    const item = items.find((i) => i.externalId === externalId)
    expect(item).toBeTruthy()
    expect(item!.status).toBe('needs_review')
    expect(item!.extractionConfidence).toBeCloseTo(0.42)
    expect(item!.suggestedTagCount).toBe(1)
  })

  it('carries the latest judgment on a queue row', async () => {
    await AppDataSource.query(
      `INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted, created_at)
       VALUES ($1, 'typesafe/jev-1.14', $2, 0.3, 0.72, false, now() - interval '1 hour'),
              ($1, 'typesafe/jev-1.14', $3, 0.41, 0.72, false, now())`,
      [
        docId,
        JSON.stringify({ title: { value: 'x', p: 0.3 } }),
        JSON.stringify({ authors: { value: 'A', p: 0.41 } }),
      ],
    )
    const items = await getReviewQueue()
    const item = items.find((i) => i.externalId === externalId)!
    expect(item.judge).toMatchObject({
      score: 0.41,
      threshold: 0.72,
      promoted: false,
      error: null,
      fields: { authors: { value: 'A', p: 0.41 } },
    })
  })

  it('lists judge-promoted searchable docs, weakest score first', async () => {
    const make = async (suffix: string, score: number) => {
      const [row] = await AppDataSource.query(
        `INSERT INTO documents (external_id, s3_key, title, status, verified_by)
         VALUES ($1, $2, 'Judge Doc', 'searchable', 'judge') RETURNING id`,
        [`${externalId}_${suffix}`, `documents/${externalId}_${suffix}.pdf`],
      )
      await AppDataSource.query(
        `INSERT INTO metadata_judgments (document_id, model, fields, score, threshold, promoted)
         VALUES ($1, 'typesafe/jev-1.14', '{}', $2, 0.72, true)`,
        [row.id, score],
      )
      return row.id as string
    }
    const high = await make('high', 0.97)
    const low = await make('low', 0.75)
    try {
      const items = await getJudgePromoted()
      const ids = items.map((i) => i.id)
      expect(ids.indexOf(low)).toBeLessThan(ids.indexOf(high))
      const lowItem = items.find((i) => i.id === low)!
      expect(lowItem.judge!.score).toBeCloseTo(0.75)
      expect(lowItem.promotedAt).toBeTruthy()
    } finally {
      await AppDataSource.query(
        `DELETE FROM documents WHERE id = ANY($1::uuid[])`,
        [[high, low]],
      )
    }
  })
})
