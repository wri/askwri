import { NIGHTLY_NOTE, REINGEST_NOTE, parseStatusLine } from '@/lib/parseStatus'

const job = (over: Record<string, unknown> = {}) => ({
  status: 'queued',
  parseMode: 'nightly',
  awaitingBatch: true,
  ...over,
})

describe('parseStatusLine', () => {
  it('says the document waits for tonight', () => {
    expect(
      parseStatusLine({ job: job(), pendingPages: 12, submittedPages: 0 }),
    ).toBe(
      "Waiting for tonight's parse batch (12 pages), sent at midnight US Eastern.",
    )
  })
  it('says the pages are in the batch', () => {
    expect(
      parseStatusLine({ job: job(), pendingPages: 0, submittedPages: 40 }),
    ).toBe("In tonight's parse batch (40 pages); expected by morning.")
  })
  it('says nothing when the job is not parked', () => {
    expect(
      parseStatusLine({
        job: job({ awaitingBatch: false }),
        pendingPages: 3,
        submittedPages: 0,
      }),
    ).toBeNull()
    expect(
      parseStatusLine({
        job: job({ status: 'done' }),
        pendingPages: 0,
        submittedPages: 0,
      }),
    ).toBeNull()
    expect(
      parseStatusLine({ job: null, pendingPages: 0, submittedPages: 0 }),
    ).toBeNull()
  })
})

it('keeps the agreed nightly wording', () => {
  expect(NIGHTLY_NOTE).toBe(
    'New documents are parsed in the nightly batch (midnight US Eastern) at half the cost. Please check back in the morning. Use Parse now only if you need the document today.',
  )
  expect(REINGEST_NOTE).toBe(
    'Re-queued. A changed PDF waits for the nightly batch (midnight US Eastern); an unchanged one re-uses its stored text and runs at once.',
  )
})
