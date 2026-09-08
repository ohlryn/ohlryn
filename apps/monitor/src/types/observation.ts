export type Availability = 'available' | 'unknown' | 'unavailable'

export type AvailabilityReason =
  | 'runtime-missing'
  | 'observation-not-recorded'
  | 'artifact-not-recorded'
  | 'artifact-corrupt'
  | 'artifact-unsupported'
  | 'runtime-updating'
  | 'actual-fee-not-recorded'
  | 'cost-reconcile-pending'
  | 'cost-reconcile-failed'
  | 'cost-history-unavailable'
  | 'account-observation-failed'
  | 'account-ledger-unsupported'
  | 'account-baseline-unavailable'
  | 'market-observation-failed'
  | 'runtime-stale'

export interface ObservationValue<T> {
  availability: Availability
  reason: AvailabilityReason | null
  value: T | null
}

export interface ProcessObservation {
  status: string
  started_at: string
  last_tick_at: string | null
  stopped_at: string | null
  orders_enabled: boolean
  tick_interval_seconds: number
  ticks: number
}

export interface SafetyObservation {
  artifact_status: string
  schema_version: number | null
  revision: number | null
  state: string
  incident_id: string | null
  occurred_at: string | null
  trigger: string | null
  source: string | null
  reason: string | null
  exposure_allowed: boolean
}

export interface ManagedOrder {
  client_order_id: string
  venue_order_id: string | null
  instrument_id: string
  strategy_id: string | null
  side: string
  order_type: string
  status: string
  amount: number
  price: number | null
  filled_quantity: number
  average_fill_price: number
  reduce_only: boolean
  created_at: string
  updated_at: string
}

export interface Trade {
  trade_id: number | null
  instrument_id: string
  side: string
  opened_at: string
  closed_at: string | null
  entry_price: number
  exit_price: number | null
  amount: number
  pnl: number
  pnl_percent: number
  actual_fee: ObservationValue<number>
}

export interface Position {
  trade_id: number | null
  instrument_id: string
  side: string
  opened_at: string
  amount: number
  average_price: number
  stake_amount: number
  leverage: number
}

export interface StrategyObservation {
  strategy_id: string
  trades: Trade[]
  positions: Position[]
}

export interface Reconciliation {
  event_id: string
  instrument_id: string
  occurred_at: string
  severity: string
  kind: string
  expected_direction: string | null
  expected_quantity: number | null
  observed_direction: string | null
  observed_quantity: number | null
}

export interface CostReconcileObservation {
  pending: number
  failed: number
  unavailable: number
  unmatched: number
  orphan: number
  last_success_at: string | null
}

export interface EvidenceObservation {
  refused: number
  limit_breaches: number
  submitted: number
  cancelled: number
  suppressed: number
  unmanaged_orders: number
  reconciliations: ObservationValue<Reconciliation[]>
  costs?: ObservationValue<CostReconcileObservation>
}

export interface Snapshot {
  api_version: 'v1'
  runtime_id: string
  revision: string
  captured_at: string
  safety: SafetyObservation
  process: ObservationValue<ProcessObservation>
  orders: ObservationValue<ManagedOrder[]>
  strategies: ObservationValue<StrategyObservation[]>
  evidence: ObservationValue<EvidenceObservation>
}

export interface PerformanceBreakdown {
  instrument_id: string | null
  strategy_id: string | null
  trade_count: number
  win_count: number
  loss_count: number
  gross_realized_pnl: number
  commission: ObservationValue<number>
  funding: ObservationValue<number>
  net_realized_pnl: ObservationValue<number>
}

export interface CumulativePerformancePoint {
  trade_id: number
  at: string
  gross_realized_pnl: number
  net_realized_pnl: ObservationValue<number>
}

export interface PeriodPerformance {
  period: string
  trade_count: number
  gross_realized_pnl: number
  net_realized_pnl: ObservationValue<number>
}

export interface LivePerformance {
  closed_trade_count: number
  open_trade_count: number
  win_count: number
  loss_count: number
  win_rate: number | null
  profit_factor: number | null
  gross_realized_pnl: number
  commission: ObservationValue<number>
  funding: ObservationValue<number>
  net_realized_pnl: ObservationValue<number>
  return_on_baseline: ObservationValue<number>
  first_trade_at: string | null
  last_trade_at: string | null
  per_instrument: PerformanceBreakdown[]
  per_strategy: PerformanceBreakdown[]
  cumulative: CumulativePerformancePoint[]
  daily: PeriodPerformance[]
}

export interface DiagnosticEvent {
  event_id: string
  kind: string
  severity: string
  instrument_id: string
  occurred_at: string
  status: string | null
  strategy_id: string | null
  side: string | null
  order_type: string | null
  role: string | null
  logical_risk: string | null
  tag: string | null
  client_order_id: string | null
  venue_order_id: string | null
  fill_quantity: number
  fill_price: number
}

export interface LiveDiagnostics {
  total_events: number
  events: DiagnosticEvent[]
  next_cursor: string | null
}

export interface AccountMonitorObservation {
  currency: string
  baseline_at: string
  baseline_equity: number
  total_equity: number
  wallet_balance: number
  free: number
  used: number
  unrealized_pnl: number
}

export interface AccountCashFlowObservation {
  event_id: string
  kind: string
  amount: number
  asset: string
  event_time: string
}

export interface AccountCashFlowHistory {
  observed_from: string
  observed_to: string
  flows: AccountCashFlowObservation[]
}

export interface MonitorCandle {
  open_time: string
  open: number
  high: number
  low: number
  close: number
  volume: number
}

export interface InstrumentMonitorObservation {
  instrument_id: string
  current_price: ObservationValue<number>
  candles: MonitorCandle[]
}

export interface StrategyMonitorObservation {
  strategy_id: string
  primary_timeframe: string
  capital_weight: number
  universe_snapshot_identity: string | null
  instruments: InstrumentMonitorObservation[]
}

export interface RuntimeMonitorSnapshot {
  captured_at: string
  account: ObservationValue<AccountMonitorObservation>
  cash_flows: ObservationValue<AccountCashFlowHistory>
  strategies: ObservationValue<StrategyMonitorObservation[]>
}

export interface SnapshotMessage {
  type: 'snapshot'
  snapshot: Snapshot
}

export interface DeltaMessage {
  type: 'delta'
  api_version: 'v1'
  runtime_id: string
  from_revision: string
  revision: string
  captured_at: string
  changes: Partial<
    Pick<Snapshot, 'safety' | 'process' | 'orders' | 'strategies' | 'evidence'>
  >
}

export type StreamMessage = SnapshotMessage | DeltaMessage
