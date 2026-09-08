import { useConnectionStore } from './connectionStore'
import { getMonitorAccessToken, setMonitorAccessToken } from '../services/authSession'

describe('connection store', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    useConnectionStore.setState({ connections: [], selectedConnectionId: null })
  })

  it('stores only the display name and isolated bot server URL', () => {
    const id = useConnectionStore.getState().addConnection({
      name: ' Local canary ',
      baseUrl: 'http://127.0.0.1:8000/',
    })

    expect(useConnectionStore.getState().connections).toEqual([
      {
        id,
        name: 'Local canary',
        baseUrl: 'http://127.0.0.1:8000',
      },
    ])
    expect(localStorage.getItem('ohlryn-monitor-connections')).not.toContain('runtimeId')
    expect(Object.hasOwn(useConnectionStore.getState().connections[0], 'runtimeId')).toBe(false)
    expect(localStorage.getItem('ohlryn-monitor-connections')).not.toMatch(
      /password|username|account/i,
    )
  })

  it('restores legacy connections while dropping their runtime ID field', async () => {
    localStorage.setItem(
      'ohlryn-monitor-connections',
      JSON.stringify({
        version: 1,
        state: {
          connections: [
            {
              id: 'legacy-bot',
              name: 'Legacy bot',
              baseUrl: 'http://127.0.0.1:8000',
              runtimeId: 'legacy-runtime',
            },
          ],
          selectedConnectionId: 'legacy-bot',
        },
      }),
    )

    await useConnectionStore.persist.rehydrate()

    expect(useConnectionStore.getState().connections).toEqual([
      {
        id: 'legacy-bot',
        name: 'Legacy bot',
        baseUrl: 'http://127.0.0.1:8000',
      },
    ])
  })

  it('rejects a server URL that cannot identify an HTTP endpoint', () => {
    expect(() =>
      useConnectionStore.getState().addConnection({
        name: 'Invalid endpoint',
        baseUrl: 'file:///private/runtime',
      }),
    ).toThrow(/HTTP or HTTPS/i)
  })

  it('updates and removes a connection without retaining deleted values', () => {
    const id = useConnectionStore.getState().addConnection({
      name: 'Canary',
      baseUrl: 'http://127.0.0.1:8000',
    })
    useConnectionStore.getState().updateConnection(id, {
      name: 'Canary renamed',
      baseUrl: 'https://monitor.example.test/root/',
    })
    useConnectionStore.getState().selectConnection(id)
    setMonitorAccessToken(id, 'session-secret')

    expect(useConnectionStore.getState().connections[0]).toMatchObject({
      name: 'Canary renamed',
      baseUrl: 'https://monitor.example.test/root',
    })

    useConnectionStore.getState().removeConnection(id)
    expect(useConnectionStore.getState()).toMatchObject({
      connections: [],
      selectedConnectionId: null,
    })
    expect(getMonitorAccessToken(id)).toBeUndefined()
  })
})
