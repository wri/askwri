import { render, screen, fireEvent } from '@testing-library/react'
import '@testing-library/jest-dom'
import { JudgePanel } from '@/app/admin/components/JudgePanel'
import ChakraProvider from '@/app/Providers/ChakraProvider'
import type { LatestJudgment } from '@/lib/judge'

const judgment: LatestJudgment = {
  score: 0.74,
  threshold: 0.72,
  promoted: true,
  error: null,
  model: 'typesafe/jev-1.14',
  fields: {
    title: { value: 'x', p: 0.97 },
    authors: { value: 'y', p: 0.74 },
    doi: { skipped: 'not judged' },
  },
}

const renderPanel = (p: Partial<Parameters<typeof JudgePanel>[0]> = {}) =>
  render(
    <ChakraProvider>
      <JudgePanel
        judgment={judgment}
        verifiedBy='judge'
        busy={false}
        onConfirm={() => {}}
        {...p}
      />
    </ChakraProvider>,
  )

describe('JudgePanel (jsdom)', () => {
  it('renders nothing without a judgment', () => {
    renderPanel({ judgment: null })
    expect(screen.queryByText('Metadata judge')).not.toBeInTheDocument()
  })

  it('shows per-field probabilities, skips, and the verdict summary', () => {
    renderPanel()
    expect(screen.getByText('0.97 likely correct')).toBeInTheDocument()
    expect(
      screen.getByText('not checked (set by not judged)'),
    ).toBeInTheDocument()
    expect(screen.getByText(/Score 0\.74/)).toBeInTheDocument()
    expect(screen.getByText(/threshold 0\.72/)).toBeInTheDocument()
  })

  it('Confirm reports the human check', () => {
    const onConfirm = jest.fn()
    renderPanel({ onConfirm })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    expect(onConfirm).toHaveBeenCalledTimes(1)
  })

  it('hides Confirm and the promotion note once a person confirmed', () => {
    renderPanel({ verifiedBy: 'human' })
    expect(
      screen.queryByRole('button', { name: 'Confirm' }),
    ).not.toBeInTheDocument()
    expect(screen.queryByText(/Promoted automatically/)).not.toBeInTheDocument()
  })

  it('surfaces a judge error instead of the field table', () => {
    renderPanel({
      judgment: { ...judgment, error: 'timeout', fields: {} },
    })
    expect(screen.getByText('No verdict: timeout')).toBeInTheDocument()
  })
})
