import {
  ObservationApiError,
  fetchDiagnostics,
  fetchPerformance,
  fetchRuntimeMonitor,
  fetchSnapshot,
  parseStreamMessage,
  websocketUrl,
} from './observationApi'
import type { MonitorConnection } from '../types/connection'
import { exampleSnapshot } from '../demo/exampleSnapshot'
import { setMonitorAccessToken } from './authSession'

const connection: MonitorConnection = {
  id: 'local-canary',
  name: 'Local canary',
  baseUrl: 'http://127.0.0.1:8000/',
}

const snapshotPayload = {
  ...exampleSnapshot,
  runtime_id: 'canary one',
}

describe('observation API', () => {
  beforeEach(() => {
    sessionStorage.clear()
  })

  it('addresses a bot by its server URL without a runtime path segment', () => {
    const endpointConnection = {
      id: 'isolated-bot',
      name: 'Isolated bot',
      baseUrl: 'https://monitor.example.test/bot-a',
    }

    expect(websocketUrl(endpointConnection)).toBe(
      'wss://monitor.example.test/bot-a/api/v1/ws',
    )
  })

  it('sends the session access token as a Bearer header without placing it in the URL', async () => {
    setMonitorAccessToken(connection.id, 'session-secret')
    const request = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      void input
      void init
      return new Response(JSON.stringify(snapshotPayload))
    })

    await fetchSnapshot(connection, undefined, request)

    expect(request).toHaveBeenCalledWith(
      'http://127.0.0.1:8000/api/v1/snapshot',
      expect.objectContaining({
        headers: {
          Accept: 'application/json',
          Authorization: 'Bearer session-secret',
        },
      }),
    )
    expect(request.mock.calls[0][0]).not.toContain('session-secret')
  })

  it('uses only GET against the isolated bot snapshot route', async () => {
    const request = vi.fn(async () => new Response(JSON.stringify(snapshotPayload)))

    await fetchSnapshot(connection, undefined, request)

    expect(request).toHaveBeenCalledWith(
      'http://127.0.0.1:8000/api/v1/snapshot',
      expect.objectContaining({ method: 'GET' }),
    )
  })

  it('derives the versioned WebSocket URL without changing the server origin', () => {
    expect(websocketUrl(connection)).toBe(
      'ws://127.0.0.1:8000/api/v1/ws',
    )
  })

  it('reports an API version mismatch as incompatible', () => {
    expect(() =>
      parseStreamMessage({
        type: 'delta',
        api_version: 'v2',
        runtime_id: 'canary',
        from_revision: 'one',
        revision: 'two',
        captured_at: '2026-08-27T05:30:00Z',
        changes: {},
      }),
    ).toThrowError(ObservationApiError)

    try {
      parseStreamMessage({ type: 'snapshot', snapshot: { ...snapshotPayload, api_version: 'v2' } })
    } catch (error) {
      expect(error).toMatchObject({ kind: 'incompatible' })
    }
  })

  it('accepts the server-owned runtime identity from the endpoint snapshot', async () => {
    const request = vi.fn(
      async () =>
        new Response(JSON.stringify({ ...snapshotPayload, runtime_id: 'different-runtime' })),
    )

    await expect(fetchSnapshot(connection, undefined, request)).resolves.toMatchObject({
      runtime_id: 'different-runtime',
    })
  })

  it('fails closed when a v1 safety payload omits an operator-critical field', async () => {
    const incompleteSafety: Record<string, unknown> = { ...snapshotPayload.safety }
    delete incompleteSafety.exposure_allowed
    const request = vi.fn(
      async () =>
        new Response(JSON.stringify({ ...snapshotPayload, safety: incompleteSafety })),
    )

    await expect(fetchSnapshot(connection, undefined, request)).rejects.toMatchObject({
      kind: 'incompatible',
    })
  })

  it('accepts the latest v1 cost reconciliation availability reasons', async () => {
    const strategy = exampleSnapshot.strategies.value?.[0]
    expect(strategy).toBeDefined()
    const trade = strategy?.trades[0]
    expect(trade).toBeDefined()
    const currentSnapshot = {
      ...snapshotPayload,
      strategies: {
        availability: 'available',
        reason: null,
        value: [
          {
            ...strategy,
            trades: [
              {
                ...trade,
                actual_fee: {
                  availability: 'unknown',
                  reason: 'cost-reconcile-pending',
                  value: null,
                },
              },
            ],
          },
        ],
      },
    }
    const request = vi.fn(async () => new Response(JSON.stringify(currentSnapshot)))

    await expect(fetchSnapshot(connection, undefined, request)).resolves.toMatchObject({
      runtime_id: 'canary one',
    })
  })

  it('fails closed when latest v1 cost reconciliation evidence has an invalid count', async () => {
    const currentSnapshot = {
      ...snapshotPayload,
      evidence: {
        ...snapshotPayload.evidence,
        value: {
          ...snapshotPayload.evidence.value,
          costs: {
            availability: 'available',
            reason: null,
            value: {
              pending: 'two',
              failed: 0,
              unavailable: 0,
              unmatched: 0,
              orphan: 0,
              last_success_at: null,
            },
          },
        },
      },
    }
    const request = vi.fn(async () => new Response(JSON.stringify(currentSnapshot)))

    await expect(fetchSnapshot(connection, undefined, request)).rejects.toMatchObject({
      kind: 'incompatible',
    })
  })

  it('fetches performance and diagnostics through GET-only bot endpoint routes', async () => {
    setMonitorAccessToken(connection.id, 'session-secret')
    const performanceRequest = vi.fn(async () =>
      new Response(
        JSON.stringify({
          availability: 'available',
          reason: null,
          value: {
            closed_trade_count: 1,
            open_trade_count: 0,
            win_count: 1,
            loss_count: 0,
            win_rate: 1,
            profit_factor: null,
            gross_realized_pnl: 20,
            commission: { availability: 'available', reason: null, value: 1.5 },
            funding: { availability: 'available', reason: null, value: -0.25 },
            net_realized_pnl: { availability: 'available', reason: null, value: 18.75 },
            return_on_baseline: { availability: 'available', reason: null, value: 1.875 },
            first_trade_at: '2026-08-01T00:00:00Z',
            last_trade_at: '2026-08-02T00:00:00Z',
            per_instrument: [],
            per_strategy: [],
            cumulative: [
              {
                trade_id: 7,
                at: '2026-08-02T00:00:00Z',
                gross_realized_pnl: 20,
                net_realized_pnl: { availability: 'available', reason: null, value: 18.75 },
              },
            ],
            daily: [
              {
                period: '2026-08-02',
                trade_count: 1,
                gross_realized_pnl: 20,
                net_realized_pnl: { availability: 'available', reason: null, value: 18.75 },
              },
            ],
          },
        }),
      ),
    )
    const diagnosticsRequest = vi.fn(async () =>
      new Response(
        JSON.stringify({
          availability: 'available',
          reason: null,
          value: {
            total_events: 1,
            next_cursor: null,
            events: [
              {
                event_id: 'event-1',
                kind: 'fill_applied',
                severity: 'info',
                instrument_id: 'BTC/USDT:USDT',
                occurred_at: '2026-08-01T00:00:00Z',
                status: 'filled',
                strategy_id: 'momentum',
                side: 'buy',
                order_type: 'limit',
                role: 'primary',
                logical_risk: 'increase',
                tag: 'entry',
                client_order_id: 'client-1',
                venue_order_id: 'venue-1',
                fill_quantity: 0.25,
                fill_price: 60000,
              },
            ],
          },
        }),
      ),
    )

    await expect(fetchPerformance(connection, undefined, performanceRequest)).resolves.toMatchObject({
      value: { net_realized_pnl: { value: 18.75 } },
    })
    await expect(fetchDiagnostics(connection, 25, undefined, diagnosticsRequest)).resolves.toMatchObject({
      value: { total_events: 1 },
    })
    expect(performanceRequest).toHaveBeenCalledWith(
      'http://127.0.0.1:8000/api/v1/performance',
      expect.objectContaining({
        method: 'GET',
        headers: {
          Accept: 'application/json',
          Authorization: 'Bearer session-secret',
        },
      }),
    )
    expect(diagnosticsRequest).toHaveBeenCalledWith(
      'http://127.0.0.1:8000/api/v1/diagnostics?limit=25',
      expect.objectContaining({ method: 'GET' }),
    )
  })

  it('rejects diagnostics that expose a field outside the public event contract', async () => {
    const request = vi.fn(async () =>
      new Response(
        JSON.stringify({
          availability: 'available',
          reason: null,
          value: {
            total_events: 1,
            next_cursor: null,
            events: [{ raw_venue_payload: { api_key: 'secret' } }],
          },
        }),
      ),
    )

    await expect(fetchDiagnostics(connection, 25, undefined, request)).rejects.toMatchObject({
      kind: 'incompatible',
    })
  })

  it('parses account and candle observations from the read-only market route', async () => {
    const request = vi.fn(async () =>
      new Response(
        JSON.stringify({
          availability: 'available',
          reason: null,
          value: {
            captured_at: '2026-08-28T12:00:00Z',
            account: {
              availability: 'available',
              reason: null,
              value: {
                currency: 'USDT',
                baseline_at: '2026-08-01T12:00:00Z',
                baseline_equity: 10000,
                total_equity: 10250,
                wallet_balance: 10000,
                free: 8000,
                used: 2000,
                unrealized_pnl: 250,
              },
            },
            cash_flows: {
              availability: 'available',
              reason: null,
              value: {
                observed_from: '2026-07-29T12:00:00Z',
                observed_to: '2026-08-28T12:00:00Z',
                flows: [],
              },
            },
            strategies: {
              availability: 'available',
              reason: null,
              value: [
                {
                  strategy_id: 'momentum',
                  primary_timeframe: '1h',
                  capital_weight: 0.5,
                  universe_snapshot_identity: null,
                  instruments: [
                    {
                      instrument_id: 'BTC/USDT:USDT',
                      current_price: { availability: 'available', reason: null, value: 60100 },
                      candles: [
                        {
                          open_time: '2026-08-28T11:00:00Z',
                          open: 59500,
                          high: 60200,
                          low: 59000,
                          close: 60000,
                          volume: 25,
                        },
                      ],
                    },
                  ],
                },
              ],
            },
          },
        }),
      ),
    )

    await expect(fetchRuntimeMonitor(connection, undefined, request)).resolves.toMatchObject({
      value: { account: { value: { total_equity: 10250 } } },
    })
    expect(request).toHaveBeenCalledWith(
      'http://127.0.0.1:8000/api/v1/market',
      expect.objectContaining({ method: 'GET' }),
    )
  })
})
