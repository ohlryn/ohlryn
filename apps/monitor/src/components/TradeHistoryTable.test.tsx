import { render, screen } from '@testing-library/react'
import { TradeHistoryTable } from './TradeHistoryTable'
import { exampleSnapshot } from '../demo/exampleSnapshot'

describe('TradeHistoryTable', () => {
  it('does not turn an unrecorded actual fee into zero', () => {
    const trades = exampleSnapshot.strategies.value?.[0]?.trades ?? []
    render(<TradeHistoryTable trades={trades} />)

    expect(screen.getByText('Not recorded · actual-fee-not-recorded')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /detail|close/i })).not.toBeInTheDocument()
  })
})
