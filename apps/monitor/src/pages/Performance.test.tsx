import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { useConnectionStore } from '../store/connectionStore'
import { Performance } from './Performance'

afterEach(() => vi.unstubAllGlobals())

describe('Performance', () => {
  it('keeps unreconciled net P&L unknown instead of displaying gross as net', async () => {
    useConnectionStore.setState({
      connections: [{ id: 'canary', name: 'Canary', baseUrl: 'http://127.0.0.1:8000' }],
      selectedConnectionId: 'canary',
    })
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      availability: 'available', reason: null, value: {
        closed_trade_count: 1, open_trade_count: 0, win_count: 1, loss_count: 0,
        win_rate: 1, profit_factor: null, gross_realized_pnl: 20,
        commission: { availability: 'unknown', reason: 'cost-reconcile-pending', value: null },
        funding: { availability: 'available', reason: null, value: 0 },
        net_realized_pnl: { availability: 'unknown', reason: 'cost-reconcile-pending', value: null },
        return_on_baseline: { availability: 'unknown', reason: 'cost-reconcile-pending', value: null },
        first_trade_at: '2026-08-01T00:00:00Z', last_trade_at: '2026-08-02T00:00:00Z',
        per_instrument: [], per_strategy: [], cumulative: [], daily: [],
      },
    }))))

    render(<MemoryRouter initialEntries={['/performance/canary']}><Routes><Route path="/performance/:connectionId" element={<Performance />} /></Routes></MemoryRouter>)

    expect((await screen.findAllByText('cost-reconcile-pending')).length).toBeGreaterThan(0)
    expect(screen.getByText('20')).toBeInTheDocument()
  })
})
