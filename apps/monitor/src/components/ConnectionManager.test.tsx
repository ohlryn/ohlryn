import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ConnectionManager } from './ConnectionManager'
import { useConnectionStore } from '../store/connectionStore'
import { fetchSnapshot } from '../services/observationApi'

vi.mock('../services/observationApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/observationApi')>()
  return { ...actual, fetchSnapshot: vi.fn() }
})

describe('ConnectionManager', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    useConnectionStore.setState({ connections: [], selectedConnectionId: null })
    vi.mocked(fetchSnapshot).mockReset()
  })

  it('defaults a new connection to the monitor origin for same-origin local transport', async () => {
    const user = userEvent.setup()
    render(<ConnectionManager onClose={() => undefined} />)

    await user.click(screen.getByRole('button', { name: /add connection/i }))

    expect(screen.getByLabelText(/server base url/i)).toHaveValue(window.location.origin)
    expect(screen.queryByLabelText(/runtime id/i)).not.toBeInTheDocument()
  })

  it('validates and saves monitor auth only for the browser session', async () => {
    vi.mocked(fetchSnapshot).mockResolvedValue({
      api_version: 'v1',
      runtime_id: 'canary',
    } as never)
    const user = userEvent.setup()
    render(<ConnectionManager onClose={() => undefined} />)

    await user.click(screen.getByRole('button', { name: /add connection/i }))
    await user.type(screen.getByLabelText(/connection name/i), 'Local canary')
    await user.clear(screen.getByLabelText(/server base url/i))
    await user.type(screen.getByLabelText(/server base url/i), 'http://127.0.0.1:8000')
    await user.type(screen.getByLabelText(/monitor access token/i), 'session-secret')
    await user.click(screen.getByRole('button', { name: /verify & save/i }))

    expect(await screen.findByText(/connection verified/i)).toBeInTheDocument()
    expect(useConnectionStore.getState().connections[0]).toMatchObject({
      name: 'Local canary',
      baseUrl: 'http://127.0.0.1:8000',
    })
    const connectionId = useConnectionStore.getState().connections[0].id
    expect(sessionStorage.getItem(`ohlryn-monitor-auth:${connectionId}`)).toBe('session-secret')
    expect(localStorage.getItem('ohlryn-monitor-connections')).not.toContain('session-secret')
    expect(fetchSnapshot).toHaveBeenCalledWith(
      expect.objectContaining({ baseUrl: 'http://127.0.0.1:8000' }),
      undefined,
      fetch,
      'session-secret',
    )
  })
})
