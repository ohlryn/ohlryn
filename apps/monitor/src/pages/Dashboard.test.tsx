import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { Dashboard } from './Dashboard'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import { exampleSnapshot } from '../demo/exampleSnapshot'

describe('Dashboard', () => {
  it('prioritizes halted safety and does not collapse unavailable process state', () => {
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
            process: {
              availability: 'unavailable',
              reason: 'artifact-corrupt',
              value: null,
            },
            strategies: {
              availability: 'unavailable',
              reason: 'artifact-not-recorded',
              value: null,
            },
            evidence: {
              availability: 'unavailable',
              reason: 'runtime-stale',
              value: null,
            },
          },
          lastReceivedAt: '2026-08-27T05:30:01Z',
          error: null,
          resyncRequired: false,
        },
      },
    })

    render(
      <MemoryRouter>
        <Dashboard onManageConnections={() => undefined} />
      </MemoryRouter>,
    )

    expect(screen.getByRole('heading', { name: 'Active Processes' })).toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Processes' })).toBeInTheDocument()
    expect(screen.getByRole('listitem', { name: 'Canary' })).toBeInTheDocument()
    expect(screen.getByText('Exposure blocked')).toBeInTheDocument()
    expect(screen.getByText('account observation failed 3 consecutive times')).toBeInTheDocument()
    expect(screen.getByText('account-observation-failures')).toBeInTheDocument()
    expect(screen.getByText(/Unavailable · artifact-corrupt/i)).toBeInTheDocument()
    expect(screen.getByText(/Unavailable · artifact-not-recorded/i)).toBeInTheDocument()
    expect(screen.getByText(/Unavailable · runtime-stale/i)).toBeInTheDocument()
    expect(screen.queryByText(/0 ticks/i)).not.toBeInTheDocument()
  })

  it('shows independently addressed bot endpoints in one process overview', () => {
    const request = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(() => new Promise<Response>(() => undefined))
    const botA = {
      id: 'redacted_7a6a475244eadee5',
      name: 'Binance Sub',
      baseUrl: 'http://127.0.0.1:18010',
    }
    const botB = {
      id: 'redacted_ca6833242f8292e4',
      name: 'Bybit Adjust',
      baseUrl: 'http://127.0.0.1:18011',
    }
    useConnectionStore.setState({
      connections: [botA, botB],
      selectedConnectionId: botA.id,
    })
    useObservationStore.setState({
      states: Object.fromEntries(
        [botA, botB].map((connection) => [
          connection.id,
          {
            status: 'live' as const,
            snapshot: { ...exampleSnapshot, runtime_id: connection.id },
            lastReceivedAt: '2026-09-08T09:00:00Z',
            error: null,
            resyncRequired: false,
          },
        ]),
      ),
    })

    render(
      <MemoryRouter>
        <Dashboard onManageConnections={() => undefined} />
      </MemoryRouter>,
    )

    expect(screen.getByRole('listitem', { name: 'Binance Sub' })).toHaveTextContent(
      'http://127.0.0.1:18010',
    )
    expect(screen.getByRole('listitem', { name: 'Bybit Adjust' })).toHaveTextContent(
      'http://127.0.0.1:18011',
    )
    expect(screen.getAllByText(/^live$/i)).toHaveLength(2)
    request.mockRestore()
  })
})
