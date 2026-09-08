import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { exampleSnapshot } from '../demo/exampleSnapshot'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import type { Snapshot } from '../types/observation'
import { ConnectionDetail } from './ConnectionDetail'

describe('ConnectionDetail', () => {
  it('keeps the Vector bots route and navigates a bot card through the canonical detail route', async () => {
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
          snapshot: exampleSnapshot,
          lastReceivedAt: '2026-08-27T05:30:01Z',
          error: null,
          resyncRequired: false,
        },
      },
    })

    render(
      <MemoryRouter initialEntries={['/bots/canary']}>
        <Routes>
          <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
          <Route path="/bot/:connectionId/:pair" element={<p>Vector bot route</p>} />
        </Routes>
      </MemoryRouter>,
    )

    expect(screen.getByRole('heading', { name: 'Canary' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /canary-momentum/i }))
    expect(screen.getByText('Vector bot route')).toBeInTheDocument()
  })

  it('keeps runtime-wide orders and reconciliation visible when there are no strategies', () => {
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
            strategies: { availability: 'available', reason: null, value: [] },
          },
          lastReceivedAt: '2026-08-27T05:30:01Z',
          error: null,
          resyncRequired: false,
        },
      },
    })

    render(
      <MemoryRouter initialEntries={['/bots/canary']}>
        <Routes>
          <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(screen.getByRole('heading', { name: 'Managed orders' })).toBeInTheDocument()
    expect(screen.getByText('No managed orders')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Reconciliation' })).toBeInTheDocument()
    expect(screen.getByText('No reconciliation exceptions')).toBeInTheDocument()
  })

  it('shows the latest v1 cost reconciliation evidence without deriving a health verdict', () => {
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
    const snapshotWithCosts = {
      ...exampleSnapshot,
      evidence: {
        ...exampleSnapshot.evidence,
        value: {
          ...exampleSnapshot.evidence.value,
          costs: {
            availability: 'available',
            reason: null,
            value: {
              pending: 2,
              failed: 1,
              unavailable: 3,
              unmatched: 4,
              orphan: 5,
              last_success_at: '2026-08-29T05:19:40Z',
            },
          },
        },
      },
    } as Snapshot
    useObservationStore.setState({
      states: {
        canary: {
          status: 'live',
          snapshot: snapshotWithCosts,
          lastReceivedAt: '2026-08-29T05:20:01Z',
          error: null,
          resyncRequired: false,
        },
      },
    })

    render(
      <MemoryRouter initialEntries={['/bots/canary']}>
        <Routes>
          <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(screen.getByRole('heading', { name: 'Cost reconciliation' })).toBeInTheDocument()
    expect(screen.getByText('2 pending · 1 failed · 3 unavailable')).toBeInTheDocument()
    expect(screen.getByText('4 unmatched · 5 orphan')).toBeInTheDocument()
  })
})
