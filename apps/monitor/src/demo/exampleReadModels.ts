import type {
  LiveDiagnostics,
  LivePerformance,
  ObservationValue,
  RuntimeMonitorSnapshot,
} from '../types/observation'

const available = <T>(value: T): ObservationValue<T> => ({
  availability: 'available',
  reason: null,
  value,
})

const closes = [
  60_050, 60_180, 60_120, 60_340, 60_410, 60_360, 60_620, 60_540,
  60_710, 60_890, 60_780, 61_020, 61_110, 61_040, 61_260, 61_180,
]

export const exampleRuntimeMonitor: ObservationValue<RuntimeMonitorSnapshot> = available({
  captured_at: '2026-08-28T12:00:00+00:00',
  account: available({
    currency: 'USDT',
    baseline_at: '2026-08-01T00:00:00+00:00',
    baseline_equity: 10_000,
    total_equity: 10_432.5,
    wallet_balance: 10_310,
    free: 8_110,
    used: 2_200,
    unrealized_pnl: 122.5,
  }),
  cash_flows: available({
    observed_from: '2026-07-29T12:00:00+00:00',
    observed_to: '2026-08-28T12:00:00+00:00',
    flows: [
      {
        event_id: 'demo-deposit-1',
        kind: 'deposit',
        amount: 500,
        asset: 'USDT',
        event_time: '2026-08-03T02:30:00+00:00',
      },
    ],
  }),
  strategies: available([
    {
      strategy_id: 'canary-momentum',
      primary_timeframe: '1h',
      capital_weight: 0.6,
      universe_snapshot_identity: 'crypto-usdt-perpetuals@2026-08-28T12:00Z',
      instruments: [
        {
          instrument_id: 'BTC/USDT:USDT',
          current_price: available(61_235),
          candles: closes.map((close, index) => ({
            open_time: new Date(Date.UTC(2026, 7, 27, 21 + index)).toISOString(),
            open: close - (index % 2 === 0 ? 90 : -55),
            high: close + 140,
            low: close - 160,
            close,
            volume: 22 + index * 1.7,
          })),
        },
      ],
    },
    {
      strategy_id: 'canary-redacted_5f7bfad4f8f43baf',
      primary_timeframe: '4h',
      capital_weight: 0.4,
      universe_snapshot_identity: null,
      instruments: [
        {
          instrument_id: 'ETH/USDT:USDT',
          current_price: available(2_865.4),
          candles: closes.slice(0, 10).map((close, index) => {
            const ethClose = close / 21.25
            return {
              open_time: new Date(Date.UTC(2026, 7, 26, index * 4)).toISOString(),
              open: ethClose - 4,
              high: ethClose + 11,
              low: ethClose - 13,
              close: ethClose,
              volume: 180 + index * 13,
            }
          }),
        },
      ],
    },
  ]),
})

const net = (value: number): ObservationValue<number> => available(value)

export const examplePerformance: ObservationValue<LivePerformance> = available({
  closed_trade_count: 18,
  open_trade_count: 1,
  win_count: 11,
  loss_count: 7,
  win_rate: 61.11,
  profit_factor: 1.74,
  gross_realized_pnl: 356.8,
  commission: net(42.4),
  funding: net(-4.7),
  net_realized_pnl: net(309.7),
  return_on_baseline: net(3.097),
  first_trade_at: '2026-08-02T03:00:00+00:00',
  last_trade_at: '2026-08-28T09:00:00+00:00',
  per_instrument: [
    {
      instrument_id: 'BTC/USDT:USDT', strategy_id: null, trade_count: 12,
      win_count: 8, loss_count: 4, gross_realized_pnl: 298.2,
      commission: net(31.2), funding: net(-3.1), net_realized_pnl: net(263.9),
    },
    {
      instrument_id: 'ETH/USDT:USDT', strategy_id: null, trade_count: 6,
      win_count: 3, loss_count: 3, gross_realized_pnl: 58.6,
      commission: net(11.2), funding: net(-1.6), net_realized_pnl: net(45.8),
    },
  ],
  per_strategy: [
    {
      instrument_id: null, strategy_id: 'canary-momentum', trade_count: 12,
      win_count: 8, loss_count: 4, gross_realized_pnl: 298.2,
      commission: net(31.2), funding: net(-3.1), net_realized_pnl: net(263.9),
    },
    {
      instrument_id: null, strategy_id: 'canary-redacted_5f7bfad4f8f43baf', trade_count: 6,
      win_count: 3, loss_count: 3, gross_realized_pnl: 58.6,
      commission: net(11.2), funding: net(-1.6), net_realized_pnl: net(45.8),
    },
  ],
  cumulative: [
    { trade_id: 1, at: '2026-08-02T05:00:00+00:00', gross_realized_pnl: 54, net_realized_pnl: net(49) },
    { trade_id: 6, at: '2026-08-09T08:00:00+00:00', gross_realized_pnl: 121, net_realized_pnl: net(105) },
    { trade_id: 12, at: '2026-08-18T14:00:00+00:00', gross_realized_pnl: 238, net_realized_pnl: net(205) },
    { trade_id: 18, at: '2026-08-28T09:00:00+00:00', gross_realized_pnl: 356.8, net_realized_pnl: net(309.7) },
  ],
  daily: [
    { period: '2026-08-26', trade_count: 2, gross_realized_pnl: -18.5, net_realized_pnl: net(-23.2) },
    { period: '2026-08-27', trade_count: 1, gross_realized_pnl: 44.1, net_realized_pnl: net(39.7) },
    { period: '2026-08-28', trade_count: 2, gross_realized_pnl: 73.2, net_realized_pnl: net(65.4) },
  ],
})

export const exampleDiagnostics: ObservationValue<LiveDiagnostics> = available({
  total_events: 3,
  next_cursor: null,
  events: [
    {
      event_id: 'demo-fill-1', kind: 'fill_applied', severity: 'info',
      instrument_id: 'BTC/USDT:USDT', occurred_at: '2026-08-28T11:58:15+00:00',
      status: 'filled', strategy_id: 'canary-momentum', side: 'buy', order_type: 'limit',
      role: 'primary', logical_risk: 'increase', tag: 'entry', client_order_id: 'demo-client-1',
      venue_order_id: 'demo-venue-1', fill_quantity: 0.025, fill_price: 61_180,
    },
    {
      event_id: 'demo-order-1', kind: 'order_accepted', severity: 'info',
      instrument_id: 'ETH/USDT:USDT', occurred_at: '2026-08-28T10:42:00+00:00',
      status: 'open', strategy_id: 'canary-redacted_5f7bfad4f8f43baf', side: 'sell', order_type: 'limit',
      role: 'primary', logical_risk: 'reduce', tag: 'exit', client_order_id: 'demo-client-2',
      venue_order_id: 'demo-venue-2', fill_quantity: 0, fill_price: 0,
    },
    {
      event_id: 'demo-recovery-1', kind: 'recovery_required', severity: 'warning',
      instrument_id: 'BTC/USDT:USDT', occurred_at: '2026-08-27T22:14:00+00:00',
      status: 'resolved', strategy_id: 'canary-momentum', side: null, order_type: null,
      role: null, logical_risk: null, tag: null, client_order_id: null,
      venue_order_id: null, fill_quantity: 0, fill_price: 0,
    },
  ],
})
