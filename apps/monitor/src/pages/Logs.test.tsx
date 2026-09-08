import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { useConnectionStore } from '../store/connectionStore'
import { Logs } from './Logs'

afterEach(() => vi.unstubAllGlobals())

describe('Logs', () => {
  it('renders structured diagnostics without a raw venue payload surface', async () => {
    useConnectionStore.setState({
      connections: [{ id: 'canary', name: 'Canary', baseUrl: 'http://127.0.0.1:8000' }],
      selectedConnectionId: 'canary',
    })
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      availability: 'available', reason: null, value: { total_events: 1, next_cursor: null, events: [{
        event_id: 'event-1', kind: 'fill_applied', severity: 'info', instrument_id: 'BTC/USDT:USDT',
        occurred_at: '2026-08-01T00:00:00Z', status: 'filled', strategy_id: 'momentum',
        side: 'buy', order_type: 'limit', role: 'primary', logical_risk: 'increase', tag: 'entry',
        client_order_id: 'client-1', venue_order_id: 'venue-1', fill_quantity: 0.25, fill_price: 60000,
      }] },
    }))))

    render(<MemoryRouter initialEntries={['/logs/canary']}><Routes><Route path="/logs/:connectionId" element={<Logs />} /></Routes></MemoryRouter>)

    expect(await screen.findByText('fill applied')).toBeInTheDocument()
    expect(screen.getByText(/BTC\/USDT:USDT/)).toBeInTheDocument()
    expect(screen.queryByText(/raw venue/i)).toBeInTheDocument()
    expect(screen.queryByText(/api.?key/i)).not.toBeInTheDocument()
  })
})
