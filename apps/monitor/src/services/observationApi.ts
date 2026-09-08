import type { MonitorConnection } from '../types/connection'
import { getMonitorAccessToken } from './authSession'
import {
  exampleDiagnostics,
  examplePerformance,
  exampleRuntimeMonitor,
} from '../demo/exampleReadModels'
import type {
  DeltaMessage,
  LiveDiagnostics,
  LivePerformance,
  ObservationValue,
  RuntimeMonitorSnapshot,
  Snapshot,
  StreamMessage,
} from '../types/observation'

export type ObservationApiErrorKind = 'network' | 'not-found' | 'incompatible' | 'unauthorized'

export class ObservationApiError extends Error {
  readonly kind: ObservationApiErrorKind

  constructor(kind: ObservationApiErrorKind, message: string) {
    super(message)
    this.name = 'ObservationApiError'
    this.kind = kind
  }
}

type Fetcher = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>

const requestHeaders = (
  connection: MonitorConnection,
  accessToken?: string,
): Record<string, string> => {
  const token = accessToken === undefined ? getMonitorAccessToken(connection.id) : accessToken
  return token
    ? { Accept: 'application/json', Authorization: `Bearer ${token}` }
    : { Accept: 'application/json' }
}

const errorKind = (status: number): ObservationApiErrorKind => {
  if (status === 401) return 'unauthorized'
  if (status === 404) return 'not-found'
  return 'network'
}

const responseError = (status: number): ObservationApiError =>
  new ObservationApiError(
    errorKind(status),
    status === 401
      ? 'Monitor access token is missing or invalid'
      : `Observation server returned HTTP ${status}`,
  )

const isDemoConnection = (connection: MonitorConnection): boolean =>
  import.meta.env.DEV && connection.id === 'demo-canary'

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const requireRecord = (value: unknown, label: string): Record<string, unknown> => {
  if (!isRecord(value)) {
    throw new ObservationApiError('incompatible', `${label} must be an object`)
  }
  return value
}

const requireString = (value: unknown, label: string): string => {
  if (typeof value !== 'string') {
    throw new ObservationApiError('incompatible', `${label} must be a string`)
  }
  return value
}

const requireNullableString = (value: unknown, label: string): void => {
  if (value !== null) requireString(value, label)
}

const requireBoolean = (value: unknown, label: string): void => {
  if (typeof value !== 'boolean') {
    throw new ObservationApiError('incompatible', `${label} must be a boolean`)
  }
}

const requireNumber = (value: unknown, label: string): void => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new ObservationApiError('incompatible', `${label} must be a finite number`)
  }
}

const requireNullableNumber = (value: unknown, label: string): void => {
  if (value !== null) requireNumber(value, label)
}

const requireArray = (value: unknown, label: string): unknown[] => {
  if (!Array.isArray(value)) {
    throw new ObservationApiError('incompatible', `${label} must be an array`)
  }
  return value
}

const requireOnlyKeys = (
  value: Record<string, unknown>,
  allowed: readonly string[],
  label: string,
): void => {
  const allowedSet = new Set(allowed)
  const unexpected = Object.keys(value).find((key) => !allowedSet.has(key))
  if (unexpected) {
    throw new ObservationApiError('incompatible', `${label}.${unexpected} is not public`)
  }
}

const availabilityReasons = new Set([
  'runtime-missing',
  'observation-not-recorded',
  'artifact-not-recorded',
  'artifact-corrupt',
  'artifact-unsupported',
  'runtime-updating',
  'actual-fee-not-recorded',
  'cost-reconcile-pending',
  'cost-reconcile-failed',
  'cost-history-unavailable',
  'account-observation-failed',
  'account-ledger-unsupported',
  'account-baseline-unavailable',
  'market-observation-failed',
  'runtime-stale',
])

const validateObservationValue = (
  value: unknown,
  label: string,
  validateValue: (nested: unknown, nestedLabel: string) => void,
): void => {
  const observation = requireRecord(value, label)
  if (!['available', 'unknown', 'unavailable'].includes(String(observation.availability))) {
    throw new ObservationApiError('incompatible', `${label}.availability is invalid`)
  }
  if (
    observation.reason !== null &&
    (typeof observation.reason !== 'string' || !availabilityReasons.has(observation.reason))
  ) {
    throw new ObservationApiError('incompatible', `${label}.reason is invalid`)
  }
  if (!Object.hasOwn(observation, 'value')) {
    throw new ObservationApiError('incompatible', `${label}.value is required`)
  }
  if (observation.value !== null) validateValue(observation.value, `${label}.value`)
}

const validateProcess = (value: unknown, label: string): void => {
  const process = requireRecord(value, label)
  requireString(process.status, `${label}.status`)
  requireString(process.started_at, `${label}.started_at`)
  requireNullableString(process.last_tick_at, `${label}.last_tick_at`)
  requireNullableString(process.stopped_at, `${label}.stopped_at`)
  requireBoolean(process.orders_enabled, `${label}.orders_enabled`)
  requireNumber(process.tick_interval_seconds, `${label}.tick_interval_seconds`)
  requireNumber(process.ticks, `${label}.ticks`)
}

const validateSafety = (value: unknown, label: string): void => {
  const safety = requireRecord(value, label)
  requireString(safety.artifact_status, `${label}.artifact_status`)
  requireNullableNumber(safety.schema_version, `${label}.schema_version`)
  requireNullableNumber(safety.revision, `${label}.revision`)
  requireString(safety.state, `${label}.state`)
  for (const field of ['incident_id', 'occurred_at', 'trigger', 'source', 'reason']) {
    requireNullableString(safety[field], `${label}.${field}`)
  }
  requireBoolean(safety.exposure_allowed, `${label}.exposure_allowed`)
}

const validateManagedOrder = (value: unknown, label: string): void => {
  const order = requireRecord(value, label)
  for (const field of [
    'client_order_id',
    'instrument_id',
    'side',
    'order_type',
    'status',
    'created_at',
    'updated_at',
  ]) {
    requireString(order[field], `${label}.${field}`)
  }
  requireNullableString(order.venue_order_id, `${label}.venue_order_id`)
  requireNullableString(order.strategy_id, `${label}.strategy_id`)
  for (const field of ['amount', 'filled_quantity', 'average_fill_price']) {
    requireNumber(order[field], `${label}.${field}`)
  }
  requireNullableNumber(order.price, `${label}.price`)
  requireBoolean(order.reduce_only, `${label}.reduce_only`)
}

const validateTrade = (value: unknown, label: string): void => {
  const trade = requireRecord(value, label)
  requireNullableNumber(trade.trade_id, `${label}.trade_id`)
  for (const field of ['instrument_id', 'side', 'opened_at']) {
    requireString(trade[field], `${label}.${field}`)
  }
  requireNullableString(trade.closed_at, `${label}.closed_at`)
  requireNullableNumber(trade.exit_price, `${label}.exit_price`)
  for (const field of ['entry_price', 'amount', 'pnl', 'pnl_percent']) {
    requireNumber(trade[field], `${label}.${field}`)
  }
  validateObservationValue(trade.actual_fee, `${label}.actual_fee`, (fee, feeLabel) =>
    requireNumber(fee, feeLabel),
  )
}

const validatePosition = (value: unknown, label: string): void => {
  const position = requireRecord(value, label)
  requireNullableNumber(position.trade_id, `${label}.trade_id`)
  for (const field of ['instrument_id', 'side', 'opened_at']) {
    requireString(position[field], `${label}.${field}`)
  }
  for (const field of ['amount', 'average_price', 'stake_amount', 'leverage']) {
    requireNumber(position[field], `${label}.${field}`)
  }
}

const validateStrategy = (value: unknown, label: string): void => {
  const strategy = requireRecord(value, label)
  requireString(strategy.strategy_id, `${label}.strategy_id`)
  requireArray(strategy.trades, `${label}.trades`).forEach((trade, index) =>
    validateTrade(trade, `${label}.trades[${index}]`),
  )
  requireArray(strategy.positions, `${label}.positions`).forEach((position, index) =>
    validatePosition(position, `${label}.positions[${index}]`),
  )
}

const validateReconciliation = (value: unknown, label: string): void => {
  const entry = requireRecord(value, label)
  for (const field of ['event_id', 'instrument_id', 'occurred_at', 'severity', 'kind']) {
    requireString(entry[field], `${label}.${field}`)
  }
  requireNullableString(entry.expected_direction, `${label}.expected_direction`)
  requireNullableNumber(entry.expected_quantity, `${label}.expected_quantity`)
  requireNullableString(entry.observed_direction, `${label}.observed_direction`)
  requireNullableNumber(entry.observed_quantity, `${label}.observed_quantity`)
}

const validateCostReconcile = (value: unknown, label: string): void => {
  const costs = requireRecord(value, label)
  for (const field of ['pending', 'failed', 'unavailable', 'unmatched', 'orphan']) {
    requireNumber(costs[field], `${label}.${field}`)
  }
  requireNullableString(costs.last_success_at, `${label}.last_success_at`)
}

const validateEvidence = (value: unknown, label: string): void => {
  const evidence = requireRecord(value, label)
  for (const field of [
    'refused',
    'limit_breaches',
    'submitted',
    'cancelled',
    'suppressed',
    'unmanaged_orders',
  ]) {
    requireNumber(evidence[field], `${label}.${field}`)
  }
  validateObservationValue(
    evidence.reconciliations,
    `${label}.reconciliations`,
    (entries, entriesLabel) =>
      requireArray(entries, entriesLabel).forEach((entry, index) =>
        validateReconciliation(entry, `${entriesLabel}[${index}]`),
      ),
  )
  if (Object.hasOwn(evidence, 'costs')) {
    validateObservationValue(evidence.costs, `${label}.costs`, validateCostReconcile)
  }
}

const validateSnapshotSections = (value: Record<string, unknown>): void => {
  validateSafety(value.safety, 'safety')
  validateObservationValue(value.process, 'process', validateProcess)
  validateObservationValue(value.orders, 'orders', (orders, label) =>
    requireArray(orders, label).forEach((order, index) =>
      validateManagedOrder(order, `${label}[${index}]`),
    ),
  )
  validateObservationValue(value.strategies, 'strategies', (strategies, label) =>
    requireArray(strategies, label).forEach((strategy, index) =>
      validateStrategy(strategy, `${label}[${index}]`),
    ),
  )
  validateObservationValue(value.evidence, 'evidence', validateEvidence)
}

const normalizedBaseUrl = (baseUrl: string): URL => {
  let parsed: URL
  try {
    parsed = new URL(baseUrl)
  } catch {
    throw new ObservationApiError('incompatible', 'Server base URL is invalid')
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new ObservationApiError('incompatible', 'Server base URL must use HTTP or HTTPS')
  }
  parsed.search = ''
  parsed.hash = ''
  return parsed
}

const endpointPath = (
  suffix: 'snapshot' | 'ws' | 'performance' | 'diagnostics' | 'market',
): string => `/api/v1/${suffix}`

const readModelUrl = (
  connection: MonitorConnection,
  suffix: 'performance' | 'diagnostics' | 'market',
): URL => {
  const url = normalizedBaseUrl(connection.baseUrl)
  url.pathname = `${url.pathname.replace(/\/+$/, '')}${endpointPath(suffix)}`
  return url
}

export const snapshotUrl = (connection: MonitorConnection): string => {
  const url = normalizedBaseUrl(connection.baseUrl)
  url.pathname = `${url.pathname.replace(/\/+$/, '')}${endpointPath('snapshot')}`
  return url.toString()
}

export const websocketUrl = (connection: MonitorConnection): string => {
  const url = normalizedBaseUrl(connection.baseUrl)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.pathname = `${url.pathname.replace(/\/+$/, '')}${endpointPath('ws')}`
  return url.toString()
}

export const parseSnapshot = (payload: unknown): Snapshot => {
  const value = requireRecord(payload, 'snapshot')
  if (value.api_version !== 'v1') {
    throw new ObservationApiError(
      'incompatible',
      `Expected api_version v1, received ${String(value.api_version)}`,
    )
  }
  requireString(value.runtime_id, 'runtime_id')
  requireString(value.revision, 'revision')
  requireString(value.captured_at, 'captured_at')
  validateSnapshotSections(value)
  return value as unknown as Snapshot
}

export const parseStreamMessage = (payload: unknown): StreamMessage => {
  const value = requireRecord(payload, 'WebSocket message')
  if (value.type === 'snapshot') {
    return { type: 'snapshot', snapshot: parseSnapshot(value.snapshot) }
  }
  if (value.type !== 'delta') {
    throw new ObservationApiError('incompatible', 'Unknown WebSocket message type')
  }
  if (value.api_version !== 'v1') {
    throw new ObservationApiError(
      'incompatible',
      `Expected api_version v1, received ${String(value.api_version)}`,
    )
  }
  requireString(value.runtime_id, 'runtime_id')
  requireString(value.from_revision, 'from_revision')
  requireString(value.revision, 'revision')
  requireString(value.captured_at, 'captured_at')
  const changes = requireRecord(value.changes, 'changes')
  if (Object.hasOwn(changes, 'safety')) validateSafety(changes.safety, 'changes.safety')
  if (Object.hasOwn(changes, 'process')) {
    validateObservationValue(changes.process, 'changes.process', validateProcess)
  }
  if (Object.hasOwn(changes, 'orders')) {
    validateObservationValue(changes.orders, 'changes.orders', (orders, label) =>
      requireArray(orders, label).forEach((order, index) =>
        validateManagedOrder(order, `${label}[${index}]`),
      ),
    )
  }
  if (Object.hasOwn(changes, 'strategies')) {
    validateObservationValue(changes.strategies, 'changes.strategies', (strategies, label) =>
      requireArray(strategies, label).forEach((strategy, index) =>
        validateStrategy(strategy, `${label}[${index}]`),
      ),
    )
  }
  if (Object.hasOwn(changes, 'evidence')) {
    validateObservationValue(changes.evidence, 'changes.evidence', validateEvidence)
  }
  return value as unknown as DeltaMessage
}

export const fetchSnapshot = async (
  connection: MonitorConnection,
  signal?: AbortSignal,
  request: Fetcher = fetch,
  accessToken?: string,
): Promise<Snapshot> => {
  let response: Response
  try {
    response = await request(snapshotUrl(connection), {
      method: 'GET',
      headers: requestHeaders(connection, accessToken),
      signal,
    })
  } catch (error) {
    if (error instanceof ObservationApiError) throw error
    throw new ObservationApiError('network', 'Could not reach the observation server')
  }
  if (!response.ok) {
    throw responseError(response.status)
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    throw new ObservationApiError('incompatible', 'Observation server returned invalid JSON')
  }
  const snapshot = parseSnapshot(payload)
  return snapshot
}

const fetchJson = async (
  connection: MonitorConnection,
  url: string,
  signal: AbortSignal | undefined,
  request: Fetcher,
): Promise<unknown> => {
  let response: Response
  try {
    response = await request(url, {
      method: 'GET',
      headers: requestHeaders(connection),
      signal,
    })
  } catch (error) {
    if (error instanceof ObservationApiError) throw error
    throw new ObservationApiError('network', 'Could not reach the observation server')
  }
  if (!response.ok) {
    throw responseError(response.status)
  }
  try {
    return await response.json()
  } catch {
    throw new ObservationApiError('incompatible', 'Observation server returned invalid JSON')
  }
}

const validateNumberObservation = (value: unknown, label: string): void =>
  validateObservationValue(value, label, requireNumber)

const validatePerformanceBreakdown = (value: unknown, label: string): void => {
  const breakdown = requireRecord(value, label)
  requireNullableString(breakdown.instrument_id, `${label}.instrument_id`)
  requireNullableString(breakdown.strategy_id, `${label}.strategy_id`)
  for (const field of [
    'trade_count',
    'win_count',
    'loss_count',
    'gross_realized_pnl',
  ]) {
    requireNumber(breakdown[field], `${label}.${field}`)
  }
  for (const field of ['commission', 'funding', 'net_realized_pnl']) {
    validateNumberObservation(breakdown[field], `${label}.${field}`)
  }
}

const validatePerformance = (value: unknown, label: string): void => {
  const performance = requireRecord(value, label)
  for (const field of [
    'closed_trade_count',
    'open_trade_count',
    'win_count',
    'loss_count',
    'gross_realized_pnl',
  ]) {
    requireNumber(performance[field], `${label}.${field}`)
  }
  requireNullableNumber(performance.win_rate, `${label}.win_rate`)
  requireNullableNumber(performance.profit_factor, `${label}.profit_factor`)
  requireNullableString(performance.first_trade_at, `${label}.first_trade_at`)
  requireNullableString(performance.last_trade_at, `${label}.last_trade_at`)
  for (const field of ['commission', 'funding', 'net_realized_pnl', 'return_on_baseline']) {
    validateNumberObservation(performance[field], `${label}.${field}`)
  }
  for (const field of ['per_instrument', 'per_strategy']) {
    requireArray(performance[field], `${label}.${field}`).forEach((entry, index) =>
      validatePerformanceBreakdown(entry, `${label}.${field}[${index}]`),
    )
  }
  requireArray(performance.cumulative, `${label}.cumulative`).forEach((entry, index) => {
    const point = requireRecord(entry, `${label}.cumulative[${index}]`)
    requireNumber(point.trade_id, `${label}.cumulative[${index}].trade_id`)
    requireString(point.at, `${label}.cumulative[${index}].at`)
    requireNumber(
      point.gross_realized_pnl,
      `${label}.cumulative[${index}].gross_realized_pnl`,
    )
    validateNumberObservation(
      point.net_realized_pnl,
      `${label}.cumulative[${index}].net_realized_pnl`,
    )
  })
  requireArray(performance.daily, `${label}.daily`).forEach((entry, index) => {
    const period = requireRecord(entry, `${label}.daily[${index}]`)
    requireString(period.period, `${label}.daily[${index}].period`)
    requireNumber(period.trade_count, `${label}.daily[${index}].trade_count`)
    requireNumber(period.gross_realized_pnl, `${label}.daily[${index}].gross_realized_pnl`)
    validateNumberObservation(
      period.net_realized_pnl,
      `${label}.daily[${index}].net_realized_pnl`,
    )
  })
}

const diagnosticFields = [
  'event_id',
  'kind',
  'severity',
  'instrument_id',
  'occurred_at',
  'status',
  'strategy_id',
  'side',
  'order_type',
  'role',
  'logical_risk',
  'tag',
  'client_order_id',
  'venue_order_id',
  'fill_quantity',
  'fill_price',
] as const

const validateDiagnostic = (value: unknown, label: string): void => {
  const event = requireRecord(value, label)
  requireOnlyKeys(event, diagnosticFields, label)
  for (const field of ['event_id', 'kind', 'severity', 'instrument_id', 'occurred_at']) {
    requireString(event[field], `${label}.${field}`)
  }
  for (const field of [
    'status',
    'strategy_id',
    'side',
    'order_type',
    'role',
    'logical_risk',
    'tag',
    'client_order_id',
    'venue_order_id',
  ]) {
    requireNullableString(event[field], `${label}.${field}`)
  }
  requireNumber(event.fill_quantity, `${label}.fill_quantity`)
  requireNumber(event.fill_price, `${label}.fill_price`)
}

const validateDiagnostics = (value: unknown, label: string): void => {
  const diagnostics = requireRecord(value, label)
  requireOnlyKeys(diagnostics, ['total_events', 'events', 'next_cursor'], label)
  requireNumber(diagnostics.total_events, `${label}.total_events`)
  requireNullableString(diagnostics.next_cursor, `${label}.next_cursor`)
  requireArray(diagnostics.events, `${label}.events`).forEach((event, index) =>
    validateDiagnostic(event, `${label}.events[${index}]`),
  )
}

const parseReadModel = <T>(
  payload: unknown,
  validateValue: (value: unknown, label: string) => void,
): ObservationValue<T> => {
  validateObservationValue(payload, 'read model', validateValue)
  return payload as ObservationValue<T>
}

export const fetchPerformance = async (
  connection: MonitorConnection,
  signal?: AbortSignal,
  request: Fetcher = fetch,
): Promise<ObservationValue<LivePerformance>> => {
  if (isDemoConnection(connection)) {
    return parseReadModel(examplePerformance, validatePerformance)
  }
  const payload = await fetchJson(
    connection,
    readModelUrl(connection, 'performance').toString(),
    signal,
    request,
  )
  return parseReadModel(payload, validatePerformance)
}

export const fetchDiagnostics = async (
  connection: MonitorConnection,
  limit = 200,
  signal?: AbortSignal,
  request: Fetcher = fetch,
  cursor?: string,
  level?: 'info' | 'warning' | 'critical',
): Promise<ObservationValue<LiveDiagnostics>> => {
  if (!Number.isInteger(limit) || limit < 1 || limit > 1_000) {
    throw new ObservationApiError('incompatible', 'Diagnostics limit must be between 1 and 1000')
  }
  if (isDemoConnection(connection)) {
    const parsed = parseReadModel<LiveDiagnostics>(exampleDiagnostics, validateDiagnostics)
    if (parsed.value === null || level === undefined) return parsed
    return {
      ...parsed,
      value: {
        ...parsed.value,
        events: parsed.value.events.filter((event) => event.severity === level),
      },
    }
  }
  const url = readModelUrl(connection, 'diagnostics')
  url.searchParams.set('limit', String(limit))
  if (cursor !== undefined) url.searchParams.set('cursor', cursor)
  if (level !== undefined) url.searchParams.set('level', level)
  return parseReadModel(
    await fetchJson(connection, url.toString(), signal, request),
    validateDiagnostics,
  )
}

const validateAccountMonitor = (value: unknown, label: string): void => {
  const account = requireRecord(value, label)
  requireString(account.currency, `${label}.currency`)
  requireString(account.baseline_at, `${label}.baseline_at`)
  for (const field of ['baseline_equity', 'total_equity', 'wallet_balance', 'free', 'used', 'unrealized_pnl']) {
    requireNumber(account[field], `${label}.${field}`)
  }
}

const validateRuntimeMonitor = (value: unknown, label: string): void => {
  const monitor = requireRecord(value, label)
  requireString(monitor.captured_at, `${label}.captured_at`)
  validateObservationValue(monitor.account, `${label}.account`, validateAccountMonitor)
  validateObservationValue(monitor.cash_flows, `${label}.cash_flows`, (value, historyLabel) => {
    const history = requireRecord(value, historyLabel)
    requireString(history.observed_from, `${historyLabel}.observed_from`)
    requireString(history.observed_to, `${historyLabel}.observed_to`)
    requireArray(history.flows, `${historyLabel}.flows`).forEach((rawFlow, index) => {
      const flowLabel = `${historyLabel}.flows[${index}]`
      const flow = requireRecord(rawFlow, flowLabel)
      for (const field of ['event_id', 'kind', 'asset', 'event_time']) {
        requireString(flow[field], `${flowLabel}.${field}`)
      }
      requireNumber(flow.amount, `${flowLabel}.amount`)
    })
  })
  validateObservationValue(monitor.strategies, `${label}.strategies`, (strategies, strategiesLabel) =>
    requireArray(strategies, strategiesLabel).forEach((rawStrategy, strategyIndex) => {
      const strategyLabel = `${strategiesLabel}[${strategyIndex}]`
      const strategy = requireRecord(rawStrategy, strategyLabel)
      requireString(strategy.strategy_id, `${strategyLabel}.strategy_id`)
      requireString(strategy.primary_timeframe, `${strategyLabel}.primary_timeframe`)
      requireNumber(strategy.capital_weight, `${strategyLabel}.capital_weight`)
      requireNullableString(
        strategy.universe_snapshot_identity,
        `${strategyLabel}.universe_snapshot_identity`,
      )
      requireArray(strategy.instruments, `${strategyLabel}.instruments`).forEach(
        (rawInstrument, instrumentIndex) => {
          const instrumentLabel = `${strategyLabel}.instruments[${instrumentIndex}]`
          const instrument = requireRecord(rawInstrument, instrumentLabel)
          requireString(instrument.instrument_id, `${instrumentLabel}.instrument_id`)
          validateNumberObservation(
            instrument.current_price,
            `${instrumentLabel}.current_price`,
          )
          requireArray(instrument.candles, `${instrumentLabel}.candles`).forEach(
            (rawCandle, candleIndex) => {
              const candleLabel = `${instrumentLabel}.candles[${candleIndex}]`
              const candle = requireRecord(rawCandle, candleLabel)
              requireString(candle.open_time, `${candleLabel}.open_time`)
              for (const field of ['open', 'high', 'low', 'close', 'volume']) {
                requireNumber(candle[field], `${candleLabel}.${field}`)
              }
            },
          )
        },
      )
    }),
  )
}

export const fetchRuntimeMonitor = async (
  connection: MonitorConnection,
  signal?: AbortSignal,
  request: Fetcher = fetch,
): Promise<ObservationValue<RuntimeMonitorSnapshot>> => {
  if (isDemoConnection(connection)) {
    return parseReadModel(exampleRuntimeMonitor, validateRuntimeMonitor)
  }
  return parseReadModel(
    await fetchJson(
      connection,
      readModelUrl(connection, 'market').toString(),
      signal,
      request,
    ),
    validateRuntimeMonitor,
  )
}
