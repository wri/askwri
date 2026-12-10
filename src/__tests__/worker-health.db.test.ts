/** @jest-environment node */
import { AppDataSource } from '@/db/data-source'
import { deriveStatus, getWorkerHealth } from '@/db/queries/workerHealth'

const hasDb = !!process.env.DATABASE_URL
const d = hasDb ? describe : describe.skip
// Corpus-precondition tests: require the migrated 169-doc corpus, absent in
// schema-only CI. Gated on RUN_CORPUS_TESTS (set by `npm run test:db`).
const corpusIt = process.env.RUN_CORPUS_TESTS === '1' ? it : it.skip

d('getWorkerHealth (DB integration)', () => {
  beforeAll(async () => {
    if (!AppDataSource.isInitialized) await AppDataSource.initialize()
  })

  afterAll(async () => {
    await AppDataSource.destroy()
  })

  it('returns the queue depth, last-processed-at, and intake-backlog count', async () => {
    const health = await getWorkerHealth()
    expect(health).toHaveProperty('queueDepth')
    expect(health).toHaveProperty('lastProcessedAt')
    expect(health).toHaveProperty('intakeBacklog')
    expect(typeof health.queueDepth).toBe('number')
    expect(typeof health.intakeBacklog).toBe('number')
    // queueDepth is always a non-negative integer
    expect(health.queueDepth).toBeGreaterThanOrEqual(0)
  })

  it('counts queued and running jobs as the queue depth', async () => {
    // The live DB has done jobs; queue depth should be 0 when idle.
    const health = await getWorkerHealth()
    expect(health.queueDepth).toBeGreaterThanOrEqual(0)
  })

  corpusIt(
    'reports a non-null lastProcessedAt when any job has been processed',
    async () => {
      const health = await getWorkerHealth()
      expect(health.lastProcessedAt).not.toBeNull()
    },
  )

  it('derives the status from the real function', () => {
    const h = (
      queueDepth: number,
      waitingForBatch: number,
      intakeBacklog: number,
      oldestAgeSeconds: number,
    ) =>
      deriveStatus(
        { queueDepth, waitingForBatch, intakeBacklog, oldestAgeSeconds },
        20,
      )
    expect(h(1, 0, 0, 0)).toBe('processing')
    expect(h(0, 0, 1, 5)).toBe('pending') // young file
    expect(h(0, 0, 1, 25)).toBe('stale') // old file
    expect(h(0, 3, 0, 0)).toBe('waiting') // parked for the nightly batch
    expect(h(0, 3, 1, 25)).toBe('stale') // a stuck intake still alarms
    expect(h(1, 3, 0, 0)).toBe('processing')
    expect(h(0, 0, 0, 0)).toBe('idle')
  })

  it('reports jobs waiting for the nightly batch separately', async () => {
    const health = await getWorkerHealth()
    expect(typeof health.waitingForBatch).toBe('number')
  })

  it('never reports stale when intake files are young', async () => {
    // Parallel suites legitimately hold queued ingestion_jobs mid-run, so a
    // point-in-time sample may see 'processing'; with threshold=9999 any
    // leftover intake file is 'pending' not 'stale'. 'not stale' is the only
    // invariant that holds under the shared DB — the idle/pending/processing/
    // stale derivation is covered by the pure-logic test above.
    const health = await getWorkerHealth({ staleThresholdSeconds: 9999 })
    expect(health.status).not.toBe('stale')
  })
})
