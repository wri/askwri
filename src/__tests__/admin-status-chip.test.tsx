import { render, screen } from '@testing-library/react'
import { StatusChip } from '../app/admin/components/StatusChip'

describe('StatusChip', () => {
  it('renders the status with a plain-language tooltip', () => {
    render(<StatusChip status='needs_review' />)
    const chip = screen.getByText('needs_review')
    const help = chip.closest('[title]')!.getAttribute('title')!
    expect(help).toMatch(/metadata judge/i)
    expect(help).not.toMatch(/every ingested document/i)
  })

  it('renders unknown statuses without a tooltip crash', () => {
    render(<StatusChip status='weird' />)
    expect(screen.getByText('weird')).toBeInTheDocument()
  })
})
