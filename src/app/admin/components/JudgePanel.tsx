'use client'

import type { CSSProperties } from 'react'
import { Box, Heading, Text } from '@chakra-ui/react'
import { actionButton } from '../lib/buttonStyles'
import { FIELD_LABEL, type LatestJudgment } from '@/lib/judge'

const cell: CSSProperties = {
  padding: '4px 10px',
  borderBottom: '1px solid #eee',
  fontSize: 13,
}

/**
 * The metadata judge's latest verdict for one document: each extracted field's
 * probability of being right, the weakest highlighted against the threshold,
 * and Confirm when the judge promoted the document and no person has checked it.
 */
export const JudgePanel = ({
  judgment,
  verifiedBy,
  busy,
  onConfirm,
}: {
  judgment: LatestJudgment | null
  verifiedBy: string | null
  busy: boolean
  onConfirm: () => void
}) => {
  if (!judgment) return null
  return (
    <Box mb={6}>
      <Heading as='h3' size='sm' mb={2}>
        Metadata judge
      </Heading>
      {verifiedBy === 'judge' && (
        <Text style={{ fontSize: 13, color: '#8a5a15', marginBottom: 8 }}>
          Promoted automatically by the metadata judge; no person has checked it
          yet.
        </Text>
      )}
      {judgment.error ? (
        <Text style={{ fontSize: 13, color: '#C11101' }}>
          No verdict: {judgment.error}
        </Text>
      ) : (
        <table style={{ borderCollapse: 'collapse', marginBottom: 8 }}>
          <tbody>
            {Object.keys(FIELD_LABEL).map((f) => {
              const v = judgment.fields[f]
              if (!v) return null
              const low = typeof v.p === 'number' && v.p < judgment.threshold
              return (
                <tr key={f}>
                  <td style={cell}>{FIELD_LABEL[f]}</td>
                  <td
                    style={{
                      ...cell,
                      color: low ? '#C11101' : undefined,
                      fontWeight: low ? 600 : undefined,
                    }}
                  >
                    {v.skipped
                      ? `not checked (set by ${v.skipped})`
                      : `${(v.p ?? 0).toFixed(2)} likely correct`}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
      <Text style={{ fontSize: 12, color: '#595959', marginBottom: 8 }}>
        Score {judgment.score != null ? judgment.score.toFixed(2) : '—'} (the
        weakest field); threshold {judgment.threshold.toFixed(2)}
        {judgment.model ? ` · ${judgment.model}` : ''}
      </Text>
      {verifiedBy === 'judge' && (
        <button
          onClick={onConfirm}
          disabled={busy}
          className='admin-btn'
          style={actionButton}
          title='Mark this document’s metadata as checked by a person.'
        >
          Confirm
        </button>
      )}
    </Box>
  )
}
