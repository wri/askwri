import { FIELD_LABEL, judgeReason, weakestField } from '@/lib/judge'

const fields = {
  title: { value: 'T', p: 0.97 },
  authors: { value: 'A', p: 0.41 },
  doi: { skipped: 'human' },
}

describe('weakestField', () => {
  it('returns the lowest-probability asked field', () => {
    expect(weakestField(fields)).toEqual({ field: 'authors', p: 0.41 })
  })
  it('ignores skipped fields and handles none', () => {
    expect(weakestField({ doi: { skipped: 'human' } })).toBeNull()
    expect(weakestField(null)).toBeNull()
  })
})

describe('judgeReason', () => {
  const base = { threshold: 0.72, promoted: false, error: null, fields }
  it('names the weakest field against the threshold', () => {
    expect(judgeReason({ ...base, score: 0.41 })).toBe(
      'Judge: Authors p=0.41 (threshold 0.72)',
    )
  })
  it('reports no verdict', () => {
    expect(
      judgeReason({
        ...base,
        score: null,
        error: 'OpenRouter HTTP 403: budget',
      }),
    ).toBe('Judge: no verdict (OpenRouter HTTP 403: budget)')
  })
  it('reports a pass that was not promoted', () => {
    const passing = {
      title: { value: 'T', p: 0.97 },
      authors: { value: 'A', p: 0.9 },
    }
    expect(judgeReason({ ...base, fields: passing, score: 0.9 })).toBe(
      'Judge: passed (weakest Authors p=0.90) but was not auto-promoted',
    )
  })
  it('is null without a judgment', () => {
    expect(judgeReason(null)).toBeNull()
  })
  it('labels every extracted field', () => {
    expect(Object.keys(FIELD_LABEL)).toEqual([
      'title',
      'title_en',
      'authors',
      'doi',
      'year_published',
      'article_type',
      'wri_primary_office',
    ])
  })
})
