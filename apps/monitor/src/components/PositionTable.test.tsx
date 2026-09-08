import { render, screen } from '@testing-library/react'
import { PositionTable } from './PositionTable'
import { exampleSnapshot } from '../demo/exampleSnapshot'

describe('PositionTable', () => {
  it('ports the position view without close controls', () => {
    const positions = exampleSnapshot.strategies.value?.[0]?.positions ?? []
    render(<PositionTable positions={positions} />)

    expect(screen.getByRole('cell', { name: 'BTC/USDT:USDT' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /close/i })).not.toBeInTheDocument()
  })

  it('distinguishes a known empty position set', () => {
    render(<PositionTable positions={[]} />)
    expect(screen.getByText('No open positions')).toBeInTheDocument()
  })
})
