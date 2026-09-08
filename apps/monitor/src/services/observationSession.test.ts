import { ObservationApiError } from './observationApi'
import { ObservationSession, type WebSocketLike } from './observationSession'
import type { MonitorConnection } from '../types/connection'
import type { Snapshot } from '../types/observation'
import { setMonitorAccessToken } from './authSession'

const connection: MonitorConnection = {
  id: 'canary',
  name: 'Canary',
  baseUrl: 'http://127.0.0.1:8000',
}

const snapshot = (revision: string): Snapshot => ({
  api_version: 'v1',
  runtime_id: 'canary',
  revision,
  captured_at: '2026-08-27T05:30:00Z',
  safety: {
    artifact_status: 'available',
    schema_version: 1,
    revision: 1,
    state: 'running',
    incident_id: null,
    occurred_at: null,
    trigger: null,
    source: null,
    reason: null,
    exposure_allowed: true,
  },
  process: { availability: 'unknown', reason: 'artifact-not-recorded', value: null },
  orders: { availability: 'available', reason: null, value: [] },
  strategies: { availability: 'available', reason: null, value: [] },
  evidence: { availability: 'unknown', reason: 'artifact-not-recorded', value: null },
})

class FakeSocket implements WebSocketLike {
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: ((event: { code: number; reason: string }) => void) | null = null
  onerror: (() => void) | null = null

  close() {}

  message(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) })
  }

  disconnect() {
    this.onclose?.({ code: 1006, reason: '' })
  }

  rejectAuthentication() {
    this.onclose?.({ code: 4401, reason: 'authentication required' })
  }

  rejectOrigin() {
    this.onclose?.({ code: 4403, reason: 'origin not allowed' })
  }
}

const flush = async () => {
  await Promise.resolve()
  await Promise.resolve()
}

describe('ObservationSession', () => {
  beforeEach(() => {
    sessionStorage.clear()
  })

  it('opens WebSocket with versioned auth subprotocols from the session token', async () => {
    setMonitorAccessToken(connection.id, 'session-secret')
    const socket = new FakeSocket()
    const createSocket = vi.fn(() => socket)
    const session = new ObservationSession(connection, {
      requestSnapshot: async () => snapshot('run:2'),
      createSocket,
      onState: () => undefined,
    })

    await session.start()

    expect(createSocket).toHaveBeenCalledWith(
      'ws://127.0.0.1:8000/api/v1/ws',
      ['ohlryn.monitor.v1', 'ohlryn.auth.c2Vzc2lvbi1zZWNyZXQ'],
    )
  })

  it('stops reconnecting until the user replaces an invalid access token', async () => {
    vi.useFakeTimers()
    const requestSnapshot = vi.fn<() => Promise<Snapshot>>().mockRejectedValue(
      new ObservationApiError('unauthorized', 'Monitor access token is missing or invalid'),
    )
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      reconnectDelayMs: 10,
      onState: (state) => statuses.push(state.status),
    })

    await session.start()
    await vi.advanceTimersByTimeAsync(60_000)

    expect(requestSnapshot).toHaveBeenCalledTimes(1)
    expect(statuses.at(-1)).toBe('disconnected')
    vi.useRealTimers()
  })

  it('does not reconnect after the server rejects WebSocket authentication', async () => {
    vi.useFakeTimers()
    const socket = new FakeSocket()
    const requestSnapshot = vi.fn(async () => snapshot('run:2'))
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      createSocket: () => socket,
      reconnectDelayMs: 10,
      onState: (state) => statuses.push(state.status),
    })

    await session.start()
    socket.rejectAuthentication()
    await vi.advanceTimersByTimeAsync(60_000)

    expect(requestSnapshot).toHaveBeenCalledTimes(1)
    expect(statuses.at(-1)).toBe('disconnected')
    vi.useRealTimers()
  })

  it('does not reconnect until the server allows this web UI origin', async () => {
    vi.useFakeTimers()
    const socket = new FakeSocket()
    const requestSnapshot = vi.fn(async () => snapshot('run:2'))
    const errors: Array<string | null> = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      createSocket: () => socket,
      reconnectDelayMs: 10,
      onState: (state) => errors.push(state.error),
    })

    await session.start()
    socket.rejectOrigin()
    await vi.advanceTimersByTimeAsync(60_000)

    expect(requestSnapshot).toHaveBeenCalledTimes(1)
    expect(errors.at(-1)).toBe('This web UI origin is not allowed by the bot server')
    vi.useRealTimers()
  })

  it('performs a complete REST resync after a WebSocket revision gap', async () => {
    const requestSnapshot = vi
      .fn<() => Promise<Snapshot>>()
      .mockResolvedValueOnce(snapshot('run:2'))
      .mockResolvedValueOnce(snapshot('run:100'))
    const socket = new FakeSocket()
    const states: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      createSocket: () => socket,
      onState: (state) => states.push(`${state.status}:${state.snapshot?.revision ?? '-'}`),
    })

    await session.start()
    socket.message({
      type: 'delta',
      api_version: 'v1',
      runtime_id: 'canary',
      from_revision: 'run:99',
      revision: 'run:100',
      captured_at: '2026-08-27T05:31:00Z',
      changes: {},
    })
    await flush()

    expect(requestSnapshot).toHaveBeenCalledTimes(2)
    expect(states).toContain('stale:run:2')
    expect(states.at(-1)).toBe('live:run:100')
  })

  it('marks a closed transport disconnected and reconnects from REST', async () => {
    vi.useFakeTimers()
    const requestSnapshot = vi.fn(async () => snapshot('run:2'))
    const sockets: FakeSocket[] = []
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      createSocket: () => {
        const socket = new FakeSocket()
        sockets.push(socket)
        return socket
      },
      reconnectDelayMs: 1_000,
      onState: (state) => statuses.push(state.status),
    })

    await session.start()
    sockets[0].disconnect()
    expect(statuses.at(-1)).toBe('disconnected')

    await vi.advanceTimersByTimeAsync(1_000)
    expect(requestSnapshot).toHaveBeenCalledTimes(2)
    expect(sockets).toHaveLength(2)
    expect(statuses.at(-1)).toBe('live')
    session.stop()
    vi.useRealTimers()
  })

  it('treats a WebSocket runtime switch as incompatible', async () => {
    const socket = new FakeSocket()
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot: async () => snapshot('run:2'),
      createSocket: () => socket,
      onState: (state) => statuses.push(state.status),
    })
    await session.start()

    socket.message({
      type: 'delta',
      api_version: 'v1',
      runtime_id: 'another-runtime',
      from_revision: 'run:2',
      revision: 'run:3',
      captured_at: '2026-08-27T05:31:00Z',
      changes: {},
    })

    expect(statuses.at(-1)).toBe('incompatible')
  })

  it('treats a REST resync runtime switch as incompatible', async () => {
    const requestSnapshot = vi
      .fn<() => Promise<Snapshot>>()
      .mockResolvedValueOnce(snapshot('run:2'))
      .mockResolvedValueOnce({ ...snapshot('run:100'), runtime_id: 'another-runtime' })
    const socket = new FakeSocket()
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot,
      createSocket: () => socket,
      onState: (state) => statuses.push(state.status),
    })
    await session.start()

    socket.message({
      type: 'delta',
      api_version: 'v1',
      runtime_id: 'canary',
      from_revision: 'run:99',
      revision: 'run:100',
      captured_at: '2026-08-27T05:31:00Z',
      changes: {},
    })
    await flush()

    expect(statuses.at(-1)).toBe('incompatible')
  })

  it('ignores a pending REST result after the session is stopped', async () => {
    let resolveSnapshot: ((value: Snapshot) => void) | undefined
    const pending = new Promise<Snapshot>((resolve) => {
      resolveSnapshot = resolve
    })
    const createSocket = vi.fn(() => new FakeSocket())
    const statuses: string[] = []
    const session = new ObservationSession(connection, {
      requestSnapshot: () => pending,
      createSocket,
      onState: (state) => statuses.push(state.status),
    })

    const starting = session.start()
    session.stop()
    resolveSnapshot?.(snapshot('run:2'))
    await starting

    expect(statuses.at(-1)).toBe('disconnected')
    expect(createSocket).not.toHaveBeenCalled()
  })
})
