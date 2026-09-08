import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { BotDetail } from './BotDetail'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import { exampleSnapshot } from '../demo/exampleSnapshot'

describe('BotDetail', () => {
  it('keeps the Vector sidebar and tab workspace while preserving public observation meaning', async () => {
    const user = userEvent.setup()
    useConnectionStore.setState({
      connections: [
        {
          id: 'canary',
          name: 'Canary',
          baseUrl: 'http://127.0.0.1:8000',
        },
      ],
      selectedConnectionId: 'canary',
    })
    useObservationStore.setState({
      states: {
        canary: {
          status: 'live',
          snapshot: {
            ...exampleSnapshot,
            evidence: {
              availability: 'available',
              reason: null,
              value: {
                ...exampleSnapshot.evidence.value!,
                reconciliations: {
                  availability: 'unavailable',
                  reason: 'artifact-corrupt',
                  value: null,
                },
              },
            },
          },
          lastReceivedAt: '2026-08-27T05:30:01Z',
          error: null,
          resyncRequired: false,
        },
      },
    })

    render(
      <MemoryRouter initialEntries={['/bot/canary/canary-momentum']}>
        <Routes>
          <Route path="/bot/:connectionId/:pair" element={<BotDetail />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(screen.getByRole('heading', { name: 'canary-momentum' })).toBeInTheDocument()
    expect(screen.getByRole('complementary', { name: 'Bots' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /Open Positions/ })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tab', { name: /Trade History/ })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /Managed Orders/ })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /Reconciliation/ })).toBeInTheDocument()
    expect(screen.getByText('BTC/USDT:USDT')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /Trade History/ }))
    expect(screen.getByText('Not recorded · actual-fee-not-recorded')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /Reconciliation/ }))
    expect(screen.getByText('Unavailable · artifact-corrupt')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /close|cancel|halt|re-arm/i })).not.toBeInTheDocument()
  })
})
