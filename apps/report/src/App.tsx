import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react'
import {
  AreaSeries,
  CandlestickSeries,
  ColorType,
  createChart,
  createSeriesMarkers,
  HistogramSeries,
  LineSeries,
  LineType,
  TickMarkType,
} from 'lightweight-charts'
import reportLogo from './assets/logo-en-dark.svg'
import type { IChartApi, ISeriesApi, ISeriesMarkersPluginApi, LogicalRange, MouseEventParams, SeriesType, Time, UTCTimestamp } from 'lightweight-charts'

type Tab = 'overview' | 'strategy'
type DisplayTimezone = 'UTC' | 'Asia/Seoul'
type Manifest = {
  run_id: string
  engine: string
  start_date: string
  end_date: string
  pairs?: string[]
  strategies?: string[]
  chart_support?: string
  pair_strategies?: Array<{ pair: string; strategy: string }>
}
type Summary = Record<string, unknown>
type Trade = {
  pair?: string
  strategy_id?: string
  side?: string
  entry_date?: string
  exit_date?: string
  entry_price?: number | null
  exit_price?: number | null
  pnl?: number
  pnl_pct?: number
  total_cost?: number | null
  commission?: number | null
  funding_fee?: number | null
  r_multiple?: number
  stake_amount?: number
  entry_equity?: number
  return_reason?: string | null
  r_reason?: string | null
  return_basis?: string
  orders?: TradeOrder[]
}
type TradeOrder = {
  order_id?: string
  timestamp?: string
  position_effect?: string
  side?: string
  price?: number | null
  avg_price?: number | null
  amount?: number | null
  stake_amount?: number
  fees?: number | null
  slippage?: number | null
  realized_pnl?: number
  tag?: string | null
}
type PeriodRow = {
  period: string
  return_pct?: number
  long_return_pct?: number
  short_return_pct?: number
  mdd_pct?: number
  lowest_mdd_pct?: number
  trade_mdd_pct?: number
  trade_count?: number
  win_rate_pct?: number
  long_trade_count?: number
  long_win_rate_pct?: number
  short_trade_count?: number
  short_win_rate_pct?: number
  cost?: number
  availability?: Record<string, string | null>
}
type Candle = {
  timestamp: string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  [key: string]: string | number | null | undefined
}
type IndicatorConfig = { color?: string; width?: number; type?: string }
type ChartPayload = {
  pair: string
  strategy: string
  timeframe: string
  charts: {
    main_plot?: Record<string, IndicatorConfig>
    sub_plots?: Record<string, Record<string, IndicatorConfig>>
  }
  data: Candle[]
  indicator_unavailable?: Record<string, string>
  has_more: boolean
  has_newer?: boolean
  next_after?: string | null
  next_before: string | null
  trade_summary: { trade_count: number; win_rate_pct: number; total_pnl: number; total_pnl_pct: number | null }
  trades: Trade[]
}
type Page<T> = { data: T[]; total: number; offset: number; limit: number }
type VisibleTimeRange = { from: Time; to: Time }
type ChartTradeSelection = { trade: Trade; orders: TradeOrder[] }
type ChartSyncGroup = {
  register: (chartId: string, applyRange: (range: VisibleTimeRange, loadAdjacent: boolean) => void, applyCrosshair: (time: Time | null) => void, loadInitialRange?: boolean) => () => void
  publish: (source: string, range: VisibleTimeRange) => void
  publishCrosshair: (source: string, time: Time | null) => void
}
type MddPoint = { timestamp: string; value: number; hwm?: number; drawdown_pct: number }
type MddPayload = {
  reason?: string
  basis?: string
  mode: string
  resolution: string
  max_drawdown_pct: number | null
  points: MddPoint[]
  periods: MddPeriod[]
}
type MddPeriod = { start: string; trough: string; recovery: string | null; drawdown_pct: number; duration_days: number }
type ReportData = {
  manifest: Manifest
  summary: Summary
  trades: Trade[]
  tradeTotal: number
  periods: PeriodRow[]
  yearlyPeriods: PeriodRow[]
}

type AttributionStats = {
  trade_count?: number
  win_rate?: number
  pnl?: number
  profit_factor?: number | null
  long_pnl?: number
  short_pnl?: number
}

const summaryRows = [
  ['Return', [['roi', 'ROI', '%'], ['cagr', 'CAGR', '%'], ['yearly_r_multiple', 'Annual R', 'R'], ['avg_trade_return', 'Avg trade', '%']]],
  ['Risk', [['mdd', 'MDD', '%'], ['lowest_mdd', 'Lowest MDD', '%'], ['trade_mdd', 'Trade MDD', '%'], ['max_underwater_days', 'Underwater', ' days']]],
  ['Trading', [['win_rate', 'Win rate', '%'], ['trade_count', 'Trades', ''], ['profit_factor', 'Profit factor', 'x'], ['mean_r_multiple', 'Mean R', 'R']]],
  ['Exposure', [['market_in_time', 'Market in time', '%'], ['total_commission', 'Commission', ''], ['total_funding_fee', 'Funding', ''], ['calmar', 'Calmar', 'x']]],
] as const

function apiUrl(name: string, params: URLSearchParams = new URLSearchParams()): string {
  const url = new URL(`api/${name}`, window.location.href)
  url.search = params.toString()
  return url.toString()
}

async function loadJson<T>(name: string, params?: URLSearchParams): Promise<T> {
  const response = await fetch(apiUrl(name, params))
  if (!response.ok) { const error = await response.json().catch(() => ({})) as { error?: string }; throw new Error(error.error ?? `${name} request failed (${response.status})`) }
  return response.json() as Promise<T>
}

function valueText(value: number | string | null | undefined, suffix = ''): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value !== 'number') return String(value)
  if (!Number.isFinite(value)) return '—'
  const formatted = suffix === '' && Number.isInteger(value)
    ? value.toLocaleString()
    : value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return `${formatted}${suffix}`
}

const NOT_RECORDED = 'Not recorded'

function amountText(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return NOT_RECORDED
  if (value !== 0 && Math.abs(value) < 0.01) return value.toLocaleString(undefined, { maximumSignificantDigits: 3 })
  return valueText(value)
}

function quantityText(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : value.toLocaleString(undefined, { maximumFractionDigits: 8 })
}

function priceText(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return NOT_RECORDED
  const digits = pricePrecision(Math.abs(value))
  return value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function hasEffect(trade: Trade, ...effects: string[]): boolean {
  return trade.orders?.some((order) => effects.includes(order.position_effect?.toUpperCase() ?? '')) ?? false
}

function entryFillLabel(trade: Trade): string {
  return hasEffect(trade, 'ADD') ? 'First entry fill' : 'Entry fill'
}

function exitFillLabel(trade: Trade): string {
  return hasEffect(trade, 'REDUCE') ? 'Average exit fill' : 'Exit fill'
}

function exitFillText(trade: Trade): string {
  return trade.exit_date ? priceText(trade.exit_price) : 'Open'
}

function costSplitText(trade: Trade): string {
  return `Commission ${amountText(trade.commission)} · Funding ${amountText(trade.funding_fee)}`
}

function semanticTone(key: string, value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'neutral'
  if (key.includes('mdd') || key === 'drawdown_pct') {
    if (value <= -20) return 'negative'
    if (value < 0) return 'warning'
    return 'positive'
  }
  if (key === 'win_rate' || key === 'win_rate_pct') {
    if (value >= 55) return 'positive'
    if (value < 45) return 'negative'
    return 'neutral'
  }
  if (key === 'profit_factor') return value > 1 ? 'positive' : value < 1 ? 'negative' : 'neutral'
  const directional = ['roi', 'cagr', 'avg_trade_return', 'yearly_r_multiple', 'mean_r_multiple', 'r_multiple', 'pnl', 'pnl_pct', 'return_pct']
  if (directional.includes(key)) return value > 0 ? 'positive' : value < 0 ? 'negative' : 'neutral'
  return 'neutral'
}

function timeValue(timestamp: string | undefined): UTCTimestamp | null {
  const parsed = Date.parse(timestamp ?? '')
  return Number.isFinite(parsed) ? (Math.floor(parsed / 1000) as UTCTimestamp) : null
}

function futureCandleWhitespace(data: Candle[], timeframe: string): Array<{ time: UTCTimestamp }> {
  const last = timeValue(data.at(-1)?.timestamp)
  if (last === null) return []
  const match = /^(\d+)([smhdw])$/i.exec(timeframe.trim())
  const units: Record<string, number> = { s: 1, m: 60, h: 3600, d: 86400, w: 604800 }
  const configured = match ? Number(match[1]) * units[match[2].toLowerCase()] : 0
  const previous = timeValue(data.at(-2)?.timestamp)
  const interval = configured > 0 ? configured : previous !== null && last > previous ? Number(last) - Number(previous) : 3600
  return Array.from({ length: 2000 }, (_, index) => ({ time: (Number(last) + interval * (index + 1)) as UTCTimestamp }))
}

const CANDLE_WINDOW_PAGES = 2
type LoadedCandlePage = { cursor: string | null; payload: ChartPayload }

function combineCandlePages(pages: LoadedCandlePage[]): ChartPayload {
  const oldest = pages[0].payload
  const newest = pages.at(-1)!.payload
  const data = new Map(pages.flatMap(({ payload }) => payload.data).map((candle) => [candle.timestamp, candle]))
  const trades = new Map(pages.flatMap(({ payload }) => payload.trades).map((trade) => {
    const orderKey = trade.orders?.map((order) => order.order_id ?? `${order.timestamp}|${order.position_effect}`).join(',') ?? ''
    return [`${trade.pair}|${trade.strategy_id}|${trade.entry_date}|${trade.exit_date}|${orderKey}`, trade]
  }))
  return {
    ...newest,
    data: [...data.values()].sort((left, right) => left.timestamp.localeCompare(right.timestamp)),
    trades: [...trades.values()],
    has_more: oldest.has_more,
    next_before: oldest.next_before,
  }
}

const timestampFormatters = new Map<DisplayTimezone, Intl.DateTimeFormat>()
const tickFormatters = new Map<DisplayTimezone, Intl.DateTimeFormat>()

function dateFormatter(timezone: DisplayTimezone, ticks: boolean): Intl.DateTimeFormat {
  const cache = ticks ? tickFormatters : timestampFormatters
  let formatter = cache.get(timezone)
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(ticks ? 'en-CA' : 'sv-SE', {
      timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', ...(ticks ? { second: '2-digit' } : {}), hourCycle: 'h23',
    })
    cache.set(timezone, formatter)
  }
  return formatter
}

function compactTimestamp(value: string | undefined, timezone: DisplayTimezone = 'UTC'): string {
  if (!value) return '—'
  const timestamp = new Date(value)
  if (Number.isNaN(timestamp.getTime())) return value
  const formatted = dateFormatter(timezone, false).format(timestamp)
  return `${formatted} ${timezone === 'UTC' ? 'UTC' : 'KST'}`
}

function chartTimeText(value: Time, timezone: DisplayTimezone): string {
  if (typeof value === 'number') return compactTimestamp(new Date(value * 1000).toISOString(), timezone)
  if (typeof value === 'string') return compactTimestamp(value, timezone)
  return compactTimestamp(new Date(Date.UTC(value.year, value.month - 1, value.day)).toISOString(), timezone)
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function chartTickText(value: Time, type: TickMarkType, timezone: DisplayTimezone): string {
  const timestamp = typeof value === 'number'
    ? new Date(value * 1000)
    : typeof value === 'string'
      ? new Date(value)
      : new Date(Date.UTC(value.year, value.month - 1, value.day))
  const parts = dateFormatter(timezone, true).formatToParts(timestamp)
  const part = (name: Intl.DateTimeFormatPartTypes) => parts.find((item) => item.type === name)?.value ?? ''
  if (type === TickMarkType.Year) return part('year')
  if (type === TickMarkType.Month) return MONTHS[Number(part('month')) - 1]
  if (type === TickMarkType.DayOfMonth) return `${part('month')}-${part('day')}`
  if (type === TickMarkType.TimeWithSeconds) return `${part('hour')}:${part('minute')}:${part('second')}`
  return `${part('hour')}:${part('minute')}`
}

function FilterGroup({ label, options, selected, onChange }: {
  label: string
  options: string[]
  selected: string[]
  onChange: (values: string[]) => void
}) {
  const singular = label === 'Pairs' ? 'pair' : 'strategy'
  const allLabel = label === 'Pairs' ? 'All pairs' : 'All strategies'
  const toggle = (option: string) => {
    const next = selected.includes(option)
      ? selected.filter((item) => item !== option)
      : [...selected, option]
    onChange(next.length === options.length ? [] : next)
  }
  return (
    <div className="filter-group" aria-label={`${label} filter`}>
      <span className="filter-label">{label}<b>{selected.length === 0 ? 'All' : `${selected.length}/${options.length}`}</b></span>
      <div className="filter-options">
        <button type="button" aria-label={allLabel} className={selected.length === 0 ? 'active' : ''} aria-pressed={selected.length === 0} onClick={() => onChange([])}>All</button>
        {options.map((option) => (
          <button type="button" className={selected.includes(option) ? 'active' : ''} aria-label={`Toggle ${singular} ${option}`} aria-pressed={selected.includes(option)} onClick={() => toggle(option)} key={option}>{option}</button>
        ))}
      </div>
    </div>
  )
}

function TradesTable({ trades, timezone, onViewChart }: { trades: Trade[]; timezone: DisplayTimezone; onViewChart: (trade: Trade) => void }) {
  const [selected, setSelected] = useState<Trade | null>(null)
  if (trades.length === 0) return <div className="empty">No trades in this run.</div>
  return (
    <>
      <div className="table-wrap trades-scroll">
        <table>
          <thead><tr><th>Pair</th><th>Strategy</th><th>Side</th><th>Entry</th><th>Exit</th><th>PnL</th><th>PnL %</th><th>R</th></tr></thead>
          <tbody>
            {trades.map((trade, index) => (
              <tr className="selectable" tabIndex={0} onClick={() => setSelected(trade)} onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setSelected(trade) }
              }} key={`${trade.pair}-${trade.entry_date}-${index}`}>
                <td>{trade.pair ?? '—'}</td><td>{trade.strategy_id ?? '—'}</td>
                <td><span className={`side ${trade.side?.toLowerCase()}`}>{trade.side ?? '—'}</span></td>
                <td>{compactTimestamp(trade.entry_date, timezone)}</td><td>{trade.exit_date ? compactTimestamp(trade.exit_date, timezone) : 'Open'}</td>
                <td className={semanticTone('pnl', trade.pnl)}>{valueText(trade.pnl)}</td>
                <td title={trade.return_reason ?? trade.return_basis} className={semanticTone('pnl_pct', trade.pnl_pct)}>{valueText(trade.pnl_pct, '%')}</td>
                <td title={trade.r_reason ?? trade.return_basis} className={semanticTone('r_multiple', trade.r_multiple)}>{valueText(trade.r_multiple, 'R')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {selected && (
        <aside className="trade-detail" aria-label="Trade detail">
          <strong>{selected.pair} · {selected.strategy_id ?? '—'}</strong>
          <span>{entryFillLabel(selected)} {priceText(selected.entry_price)} → {exitFillLabel(selected)} {exitFillText(selected)}</span>
          <span>Total cost {amountText(selected.total_cost)} · {costSplitText(selected)}</span>
          <button type="button" onClick={() => onViewChart(selected)}>View price chart</button><button type="button" onClick={() => setSelected(null)}>Close</button>
        </aside>
      )}
    </>
  )
}

function periodPageKey(row: PeriodRow, period: string): string {
  if (period === 'daily' || period === 'monthly') return row.period.slice(0, 7 - (period === 'monthly' ? 3 : 0))
  if (period === 'weekly') return row.period.slice(0, 4)
  return `${Math.floor(Number(row.period.slice(0, 4)) / 10) * 10}s`
}

function summaryScalar(summary: Summary, key: string): number | string | null | undefined {
  const value: unknown = summary[key]
  if (typeof value === 'number' || typeof value === 'string') return value
  if (key === 'calmar') {
    const cagr: unknown = summary.cagr
    const mdd: unknown = summary.mdd
    if (typeof cagr === 'number' && typeof mdd === 'number' && mdd !== 0) return cagr / Math.abs(mdd)
  }
  return value === null ? null : undefined
}

function summaryGroups(summary: Summary, key: 'pair_stats' | 'strategy_stats'): Record<string, AttributionStats> {
  const value: unknown = summary[key]
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, AttributionStats>
    : {}
}

function PerformanceSummary({ summary }: { summary: Summary }) {
  return <section className="panel ledger-panel">
    <div className="section-heading compact-heading"><div><p className="eyebrow">Scorecard</p><h2>Performance summary</h2></div></div>
    <div className="table-wrap"><table className="summary-table" aria-label="Performance summary"><tbody>
      {summaryRows.map(([group, metrics]) => <tr key={group}>
        <th scope="row">{group}</th>
        {metrics.map(([key, label, suffix]) => {
          const value = summaryScalar(summary, key)
          const metadata = (summary.availability as Record<string, { reason?: string }> | undefined)?.[key]
          const basis = key === 'yearly_r_multiple' || key === 'mean_r_multiple' || key === 'avg_trade_return' ? String(summary.trade_return_basis ?? 'Gross canonical trade scoring') : String(summary.accounting ?? '')
          return <td title={metadata?.reason ?? basis} key={key}><span>{label}</span><strong className={semanticTone(key, value)}>{valueText(value, suffix)}</strong></td>
        })}
      </tr>)}
    </tbody></table></div>
    {summary.curve_basis === 'closed_trade_net_contribution' && <p>Selected total costs (gross − net): {valueText(summaryScalar(summary, 'trade_cost_total'))}. Commission/funding components require recorded trade attribution.</p>}
  </section>
}

function YearlyPerformance({ rows }: { rows: PeriodRow[] }) {
  return <section className="panel ledger-panel">
    <div className="section-heading compact-heading"><div><p className="eyebrow">History</p><h2>Yearly performance</h2></div></div>
    {rows.length === 0 ? <div className="empty compact-empty">No yearly data.</div> : <div className="table-wrap yearly-table"><table aria-label="Yearly performance">
      <thead><tr><th>Year</th><th>Annual</th><th>Long</th><th>Short</th><th>MDD</th><th>L.MDD</th><th>T.MDD</th><th>Trades</th><th>Win</th><th>L.Trades</th><th>L.Win</th><th>S.Trades</th><th>S.Win</th></tr></thead>
      <tbody>{rows.map((row) => <tr key={row.period}>
        <th scope="row">{row.period}</th>
        <td className={semanticTone('return_pct', row.return_pct)}>{valueText(row.return_pct, '%')}</td>
        <td title={row.long_return_pct == null ? row.availability?.long_return_pct ?? 'This account mark or side return was not recorded.' : undefined} className={semanticTone('return_pct', row.long_return_pct)}>{valueText(row.long_return_pct, '%')}</td>
        <td title={row.short_return_pct == null ? row.availability?.short_return_pct ?? 'This account mark or side return was not recorded.' : undefined} className={semanticTone('return_pct', row.short_return_pct)}>{valueText(row.short_return_pct, '%')}</td>
        <td title={row.mdd_pct == null ? row.availability?.mdd_pct ?? 'This account mark or side return was not recorded.' : undefined} className={semanticTone('mdd', row.mdd_pct)}>{valueText(row.mdd_pct, '%')}</td>
        <td title={row.lowest_mdd_pct == null ? row.availability?.lowest_mdd_pct ?? 'This account mark or side return was not recorded.' : undefined} className={semanticTone('mdd', row.lowest_mdd_pct)}>{valueText(row.lowest_mdd_pct, '%')}</td>
        <td title={row.trade_mdd_pct == null ? row.availability?.trade_mdd_pct ?? 'This account mark or side return was not recorded.' : undefined} className={semanticTone('mdd', row.trade_mdd_pct)}>{valueText(row.trade_mdd_pct, '%')}</td>
        <td>{valueText(row.trade_count)}</td>
        <td className={semanticTone('win_rate_pct', row.win_rate_pct)}>{valueText(row.win_rate_pct, '%')}</td>
        <td>{valueText(row.long_trade_count)}</td>
        <td className={semanticTone('win_rate_pct', row.long_win_rate_pct)}>{valueText(row.long_win_rate_pct, '%')}</td>
        <td>{valueText(row.short_trade_count)}</td>
        <td className={semanticTone('win_rate_pct', row.short_win_rate_pct)}>{valueText(row.short_win_rate_pct, '%')}</td>
      </tr>)}</tbody>
    </table></div>}
  </section>
}

function AttributionTable({ label, groups }: { label: 'Pair' | 'Strategy'; groups: Record<string, AttributionStats> }) {
  return <div className="table-wrap attribution-table"><table aria-label={`${label} performance`}>
    <thead><tr><th>{label}</th><th>Trades</th><th>Win</th><th>PnL</th><th>PF</th><th>Long PnL</th><th>Short PnL</th></tr></thead>
    <tbody>{Object.entries(groups).map(([name, stats]) => <tr key={name}><th scope="row">{name}</th><td>{valueText(stats.trade_count)}</td><td className={semanticTone('win_rate', stats.win_rate)}>{valueText(stats.win_rate, '%')}</td><td className={semanticTone('pnl', stats.pnl)}>{valueText(stats.pnl)}</td><td className={semanticTone('profit_factor', stats.profit_factor)}>{valueText(stats.profit_factor, 'x')}</td><td className={semanticTone('pnl', stats.long_pnl)}>{valueText(stats.long_pnl)}</td><td className={semanticTone('pnl', stats.short_pnl)}>{valueText(stats.short_pnl)}</td></tr>)}</tbody>
  </table></div>
}

function AttributionPerformance({ summary }: { summary: Summary }) {
  const pairs = summaryGroups(summary, 'pair_stats')
  const strategies = summaryGroups(summary, 'strategy_stats')
  if (Object.keys(pairs).length === 0 && Object.keys(strategies).length === 0) return null
  return <section className="panel attribution-panel">
    <div className="section-heading compact-heading"><div><p className="eyebrow">Attribution</p><h2>Pair &amp; strategy performance</h2></div></div>
    <div className="attribution-grid">
      {Object.keys(pairs).length > 0 && <AttributionTable label="Pair" groups={pairs} />}
      {Object.keys(strategies).length > 0 && <AttributionTable label="Strategy" groups={strategies} />}
    </div>
  </section>
}

function isoWeekRange(value: string): string {
  if (!/^\d{4}-W\d{2}$/.test(value)) return value
  const [yearText, weekText] = value.split('-W')
  const year = Number(yearText); const week = Number(weekText)
  const januaryFourth = new Date(Date.UTC(year, 0, 4))
  const monday = new Date(januaryFourth)
  monday.setUTCDate(januaryFourth.getUTCDate() - ((januaryFourth.getUTCDay() + 6) % 7) + ((week - 1) * 7))
  const sunday = new Date(monday); sunday.setUTCDate(monday.getUTCDate() + 6)
  return `${monday.toISOString().slice(0, 10)} – ${sunday.toISOString().slice(0, 10)}`
}

function periodDetails(row: PeriodRow): string {
  return `Return ${valueText(row.return_pct, '%')} · Trades ${valueText(row.trade_count)} · Win rate ${valueText(row.win_rate_pct, '%')} · Costs ${valueText(row.cost)}`
}

function MonthlyMatrix({ rows }: { rows: PeriodRow[] }) {
  const years = [...new Set(rows.map((row) => row.period.slice(0, 4)))].sort()
  return <div className="table-wrap return-table"><table className="monthly-return-table" aria-label="Monthly returns">
    <thead><tr><th>Year</th><th>Annual</th>{MONTHS.map((month) => <th key={month}>{month}</th>)}</tr></thead>
    <tbody>{years.map((year) => {
      const months = rows.filter((row) => row.period.startsWith(`${year}-`))
      const total = (months.reduce((value, row) => value * (1 + (row.return_pct ?? 0) / 100), 1) - 1) * 100
      return <tr key={year}><th scope="row">{year}</th><td className={semanticTone('return_pct', total)}><strong>{valueText(total, '%')}</strong></td>{Array.from({ length: 12 }, (_, month) => {
        const row = months.find((item) => item.period === `${year}-${String(month + 1).padStart(2, '0')}`)
        if (!row) return <td className="missing" key={month}>—</td>
        const details = periodDetails(row)
        return <td className={`period-return-cell ${semanticTone('return_pct', row.return_pct)}`} key={month}>
          <button type="button" className="period-return-detail" aria-label={`${row.period}: ${details}`} data-details={details}>{valueText(row.return_pct, '%')}</button>
        </td>
      })}</tr>
    })}</tbody>
  </table><p className="hint">Hover or focus a month to inspect trades, win rate, and costs.</p></div>
}

function PeriodReturnsTable({ rows, period }: { rows: PeriodRow[]; period: string }) {
  const label = `${period[0].toUpperCase() + period.slice(1)} returns`
  return <div className="table-wrap return-table"><table aria-label={label}>
    <thead><tr><th>Period</th><th>Return</th><th>Trades</th><th>Win</th><th>Costs</th></tr></thead>
    <tbody>{rows.map((row) => <tr key={row.period}>
      <th scope="row">{period === 'weekly' ? isoWeekRange(row.period) : row.period}</th>
      <td className={semanticTone('return_pct', row.return_pct)}>{valueText(row.return_pct, '%')}</td>
      <td>{valueText(row.trade_count)}</td>
      <td className={semanticTone('win_rate_pct', row.win_rate_pct)}>{valueText(row.win_rate_pct, '%')}</td>
      <td>{valueText(row.cost)}</td>
    </tr>)}</tbody>
  </table></div>
}

function PeriodTable({ rows, period, onPeriod }: { rows: PeriodRow[]; period: string; onPeriod: (value: string) => void }) {
  const pages = [...new Set(rows.map((row) => periodPageKey(row, period)))]
  const [selectedPage, setSelectedPage] = useState<string | null>(null)
  const requestedPage = selectedPage === null ? -1 : pages.indexOf(selectedPage)
  const page = requestedPage >= 0 ? requestedPage : Math.max(0, pages.length - 1)
  const key = pages[page]
  const visible = rows.filter((row) => periodPageKey(row, period) === key)
  return <section className="panel">
    <div className="section-heading"><div><p className="eyebrow">Performance</p><h2>Return calendar</h2></div><div className="segmented" aria-label="Performance period">{['daily', 'weekly', 'monthly', 'yearly'].map((value) => <button type="button" className={period === value ? 'active' : ''} onClick={() => onPeriod(value)} key={value}>{value[0].toUpperCase() + value.slice(1)}</button>)}</div></div>
    {rows.length === 0 ? <div className="empty">No period data for this selection.</div> : period === 'monthly' ? <MonthlyMatrix rows={rows} /> : <>
      <div className="period-pager"><button type="button" aria-label="Previous return page" disabled={page === 0} onClick={() => setSelectedPage(pages[page - 1])}>←</button><strong>{key}</strong><button type="button" aria-label="Next return page" disabled={page >= pages.length - 1} onClick={() => setSelectedPage(pages[page + 1])}>→</button></div>
      <PeriodReturnsTable rows={visible} period={period} />
    </>}
  </section>
}

function chartTimeKey(value: Time): string {
  return typeof value === 'object' ? `${value.year}-${value.month}-${value.day}` : String(value)
}

function readVisibleRange(): VisibleTimeRange | null {
  const params = new URLSearchParams(window.location.search)
  const from = Number(params.get('from'))
  const to = Number(params.get('to'))
  return Number.isFinite(from) && Number.isFinite(to) && from < to
    ? { from: from as UTCTimestamp, to: to as UTCTimestamp }
    : null
}

function numericRangeSpan(range: VisibleTimeRange | null): number | null {
  if (!range || typeof range.from !== 'number' || typeof range.to !== 'number') return null
  const span = Number(range.to) - Number(range.from)
  return span > 0 ? span : null
}

function withRangeSpan(range: VisibleTimeRange, span: number | null): VisibleTimeRange {
  if (span === null || typeof range.from !== 'number' || typeof range.to !== 'number') return range
  const center = (Number(range.from) + Number(range.to)) / 2
  return {
    from: (center - span / 2) as UTCTimestamp,
    to: (center + span / 2) as UTCTimestamp,
  }
}

function createChartSyncGroup(initialRange: VisibleTimeRange | null = null): ChartSyncGroup {
  const charts = new Map<string, { applyRange: (range: VisibleTimeRange, loadAdjacent: boolean) => void; applyCrosshair: (time: Time | null) => void }>()
  let currentRange = initialRange
  let currentCrosshair: string | null | undefined
  return {
    register(chartId, applyRange, applyCrosshair, loadInitialRange = false) {
      charts.set(chartId, { applyRange, applyCrosshair })
      if (currentRange) applyRange(currentRange, loadInitialRange)
      if (currentCrosshair === null) applyCrosshair(null)
      return () => charts.delete(chartId)
    },
    publish(source, range) {
      currentRange = range
      const url = new URL(window.location.href)
      url.searchParams.set('from', chartTimeKey(range.from))
      url.searchParams.set('to', chartTimeKey(range.to))
      window.history.replaceState(null, '', url)
      charts.forEach(({ applyRange }, chartId) => {
        if (chartId !== source) applyRange(range, true)
      })
    },
    publishCrosshair(source, time) {
      const key = time === null ? null : chartTimeKey(time)
      if (currentCrosshair === key) return
      currentCrosshair = key
      charts.forEach(({ applyCrosshair }, chartId) => {
        if (chartId !== source) applyCrosshair(time)
      })
    },
  }
}

function pricePrecision(price: number): number {
  if (price < 1) return 6
  if (price < 100) return 4
  return 2
}

const MIN_CHART_HEIGHT = 280
const MAX_CHART_HEIGHT = 900

function useResizableChartHeight(initialHeight: number) {
  const [height, setHeight] = useState(initialHeight)
  const cleanup = useRef<(() => void) | null>(null)

  useEffect(() => () => cleanup.current?.(), [])

  const clamp = (value: number) => Math.min(MAX_CHART_HEIGHT, Math.max(MIN_CHART_HEIGHT, value))
  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault()
    cleanup.current?.()
    const startY = event.clientY
    const startHeight = height
    const onPointerMove = (moveEvent: PointerEvent) => setHeight(clamp(startHeight + moveEvent.clientY - startY))
    const stop = () => {
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', stop)
      window.removeEventListener('pointercancel', stop)
      cleanup.current = null
    }
    cleanup.current = stop
    window.addEventListener('pointermove', onPointerMove)
    window.addEventListener('pointerup', stop)
    window.addEventListener('pointercancel', stop)
  }
  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
    event.preventDefault()
    setHeight((current) => clamp(current + (event.key === 'ArrowDown' ? 40 : -40)))
  }

  return { height, onPointerDown, onKeyDown }
}

function ChartResizeHandle({ label, height, onPointerDown, onKeyDown }: {
  label: string
  height: number
  onPointerDown: (event: ReactPointerEvent<HTMLDivElement>) => void
  onKeyDown: (event: ReactKeyboardEvent<HTMLDivElement>) => void
}) {
  return <div
    className="chart-resize-handle"
    role="separator"
    aria-label={label}
    aria-orientation="horizontal"
    aria-valuemin={MIN_CHART_HEIGHT}
    aria-valuemax={MAX_CHART_HEIGHT}
    aria-valuenow={height}
    tabIndex={0}
    onPointerDown={onPointerDown}
    onKeyDown={onKeyDown}
  />
}

function ChartWidthHandle({ label, span, columns, onSpan }: { label: string; span: number; columns: number; onSpan: (span: number) => void }) {
  const drag = useRef<{ startX: number; startSpan: number; unitWidth: number } | null>(null)
  useEffect(() => {
    const move = (event: PointerEvent) => {
      if (!drag.current) return
      const delta = Math.round((event.clientX - drag.current.startX) / drag.current.unitWidth)
      onSpan(Math.max(1, Math.min(columns, drag.current.startSpan + delta)))
    }
    const stop = () => { drag.current = null }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', stop)
    return () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', stop)
    }
  }, [columns, onSpan])
  return <div
    className="chart-width-handle"
    role="separator"
    aria-label={label}
    aria-orientation="vertical"
    aria-valuemin={1}
    aria-valuemax={columns}
    aria-valuenow={span}
    tabIndex={0}
    onPointerDown={(event) => {
      const gridWidth = event.currentTarget.closest('.strategy-grid')?.getBoundingClientRect().width ?? 0
      drag.current = { startX: event.clientX, startSpan: span, unitWidth: Math.max(120, gridWidth / columns) }
    }}
    onKeyDown={(event) => {
      if (event.key === 'ArrowLeft') { event.preventDefault(); onSpan(Math.max(1, span - 1)) }
      if (event.key === 'ArrowRight') { event.preventDefault(); onSpan(Math.min(columns, span + 1)) }
    }}
  />
}

function CandleChart({ payload, chartId, syncGroup, onTradeSelect, onNeedEarlier, onNeedNewer, hasNewer, timezone, hiddenIndicators, comparison }: {
  payload: ChartPayload
  chartId: string
  syncGroup: ChartSyncGroup
  onTradeSelect: (selection: ChartTradeSelection) => void
  onNeedEarlier: () => void
  onNeedNewer: () => void
  hasNewer: boolean
  timezone: DisplayTimezone
  hiddenIndicators: ReadonlySet<string>
  comparison: boolean
}) {
  const container = useRef<HTMLDivElement>(null)
  const retained = useRef<{
    instance: IChartApi
    series: Map<string, ISeriesApi<SeriesType>>
    markers: ISeriesMarkersPluginApi<Time> | null
  } | null>(null)
  const hasRegisteredRange = useRef(false)
  const lastRangeCenter = useRef<number | null>(null)
  const lastVisibleRange = useRef<VisibleTimeRange | null>(null)
  const panRangeSpan = useRef<number | null>(null)
  const resize = useResizableChartHeight(comparison ? 420 : 520)
  useLayoutEffect(() => {
    if (!container.current || payload.data.length === 0) {
      retained.current?.instance.remove()
      retained.current = null
      hasRegisteredRange.current = false
      lastRangeCenter.current = null
      return
    }
    const options = {
      autoSize: true,
      layout: { background: { type: ColorType.Solid as const, color: '#0E1830' }, textColor: '#9ca3af' },
      localization: { timeFormatter: (time: Time) => chartTimeText(time, timezone) },
      grid: { vertLines: { color: '#1f2937' }, horzLines: { color: '#1f2937' } },
      timeScale: {
        timeVisible: true,
        borderColor: '#374151',
        minBarSpacing: 0.001,
        rightOffset: 12,
        fixRightEdge: false,
        tickMarkFormatter: (time: Time, type: TickMarkType) => chartTickText(time, type, timezone),
      },
    }
    if (!retained.current) {
      retained.current = { instance: createChart(container.current, options), series: new Map(), markers: null }
    }
    const state = retained.current
    const instance = state.instance
    const timeScale = instance.timeScale()
    const previousLogicalRange = hasRegisteredRange.current ? timeScale.getVisibleLogicalRange() : null
    const anchorTime = previousLogicalRange
      ? timeScale.coordinateToTime(timeScale.width() / 2) ?? timeScale.getVisibleRange()?.from ?? null
      : null
    const previousAnchor = anchorTime === null ? null : timeScale.timeToIndex(anchorTime)
    instance.applyOptions(options)
    const used = new Set<string>()
    const getSeries = <T extends SeriesType>(key: string, create: () => ISeriesApi<T>): ISeriesApi<T> => {
      used.add(key)
      const existing = state.series.get(key)
      if (existing) return existing as ISeriesApi<T>
      const series = create()
      state.series.set(key, series as ISeriesApi<SeriesType>)
      return series
    }
    const candles = getSeries('candles', () => instance.addSeries(CandlestickSeries, {
      upColor: '#4ade80', downColor: '#fb7185', borderVisible: false, wickUpColor: '#4ade80', wickDownColor: '#fb7185',
    }))
    const precision = pricePrecision(payload.data.at(-1)?.close ?? 100)
    candles.applyOptions({
      priceFormat: { type: 'price', precision, minMove: 10 ** -precision },
      priceLineVisible: false,
    })
    const candleData = payload.data.flatMap((point) => {
      const time = timeValue(point.timestamp)
      return time === null ? [] : [{ time, open: point.open, high: point.high, low: point.low, close: point.close }]
    })
    // Attached markers index into the current candle window; clear them before replacing it.
    state.markers?.setMarkers([])
    const future = hasNewer ? [] : futureCandleWhitespace(payload.data, payload.timeframe)
    const timeline = [...candleData, ...future]
    candles.setData(timeline)
    if (payload.data.some((point) => typeof point.volume === 'number')) {
      const volume = getSeries('volume', () => instance.addSeries(HistogramSeries, {
        priceFormat: { type: 'volume' },
        priceScaleId: 'volume',
        lastValueVisible: false,
        priceLineVisible: false,
      }, 0))
      volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } })
      volume.setData(payload.data.flatMap((point) => {
        const time = timeValue(point.timestamp)
        return time === null || typeof point.volume !== 'number' ? [] : [{
          time,
          value: point.volume,
          color: point.close >= point.open ? 'rgba(74, 222, 128, .28)' : 'rgba(251, 113, 133, .28)',
        }]
      }))
    }
    const mainNames = Object.keys(payload.charts.main_plot ?? {})
    const subSeries = Object.values(payload.charts.sub_plots ?? {}).flatMap((pane, paneIndex) =>
      pane && typeof pane === 'object' ? Object.keys(pane).map((name) => ({ name, paneIndex: paneIndex + 1 })) : [],
    )
    const configs = new Map<string, IndicatorConfig>([
      ...Object.entries(payload.charts.main_plot ?? {}),
      ...Object.values(payload.charts.sub_plots ?? {}).flatMap((pane) => Object.entries(pane ?? {})),
    ])
    ;[...mainNames.map((name) => ({ name, paneIndex: 0 })), ...subSeries]
      .filter(({ name }) => !hiddenIndicators.has(name))
      .forEach(({ name, paneIndex }) => {
      const config = configs.get(name) ?? {}
      const width = Math.max(1, Math.min(4, Math.round(config.width ?? (paneIndex === 0 ? 1 : 2)))) as 1 | 2 | 3 | 4
      const kind = config.type ?? 'line'
      if (!['line', 'scatter', 'histogram'].includes(kind)) return
      const series = getSeries(`indicator:${paneIndex}:${kind}:${name}`, () => instance.addSeries(kind === 'histogram' ? HistogramSeries : LineSeries, {
        lineVisible: kind !== 'scatter',
        pointMarkersVisible: kind === 'scatter',
        pointMarkersRadius: width,
        color: config.color ?? '#ef4444',
        lineWidth: width,
        title: name,
        lastValueVisible: true,
        priceLineVisible: false,
      }, paneIndex))
      series.setData(payload.data.flatMap((point) => {
        const time = timeValue(point.timestamp)
        const value = point[name]
        return time === null ? [] : typeof value === 'number' && Number.isFinite(value) ? [{ time, value }] : [{ time }]
      }))
    })
    // Keep declared subplot indexes stable when a toggle empties a pane.
    instance.panes().forEach((pane) => pane.setPreserveEmptyPane(true))
    for (const [key, series] of state.series) {
      if (!used.has(key)) { instance.removeSeries(series); state.series.delete(key) }
    }
    type PendingMarker = {
      id: string
      time: UTCTimestamp
      position: 'aboveBar' | 'belowBar'
      color: string
      shape: 'arrowUp' | 'arrowDown' | 'circle'
      text: string
      trade: Trade
      tradeIndex: number
      order: TradeOrder
    }
    const pending: PendingMarker[] = []
    payload.trades.forEach((trade, tradeIndex) => {
      const side = trade.side?.toLowerCase() === 'short' ? 'short' : 'long'
      const orders = trade.orders?.length ? trade.orders : [
        { order_id: 'entry', timestamp: trade.entry_date, position_effect: 'OPEN', side: trade.side, avg_price: trade.entry_price, stake_amount: trade.stake_amount },
        ...(trade.exit_date ? [{ order_id: 'exit', timestamp: trade.exit_date, position_effect: 'CLOSE', side: trade.side, avg_price: trade.exit_price, realized_pnl: trade.pnl }] : []),
      ]
      orders.forEach((order, orderIndex) => {
        const time = timeValue(order.timestamp)
        if (time === null) return
        const firstTime = timeValue(payload.data[0]?.timestamp)
        const lastTime = timeValue(payload.data.at(-1)?.timestamp)
        if (firstTime !== null && lastTime !== null && (time < firstTime || time > lastTime)) return
        const effect = order.position_effect?.toUpperCase() ?? 'OPEN'
        const ratio = trade.entry_equity && order.stake_amount !== undefined
          ? order.stake_amount / trade.entry_equity * 100
          : null
        const price = order.avg_price
        const priceLabel = price === undefined || price === null ? '' : ` $${price.toFixed(precision)}`
        const ratioLabel = ratio === null ? '' : ` (${ratio.toFixed(2)}%)`
        const label = `${side === 'long' ? 'L' : 'S'}${tradeIndex + 1}`
        const realizedPct = trade.entry_equity && order.realized_pnl !== undefined
          ? order.realized_pnl / trade.entry_equity * 100
          : null
        const tradePct = trade.entry_equity && trade.pnl !== undefined
          ? trade.pnl / trade.entry_equity * 100
          : trade.pnl_pct
        const common = { id: `order-${tradeIndex}-${orderIndex}`, time, trade, tradeIndex, order }
        if (effect === 'ADD') {
          pending.push({ ...common, position: side === 'long' ? 'belowBar' : 'aboveBar', shape: 'circle', color: side === 'long' ? '#7dd3fc' : '#fca5a5', text: `+${priceLabel}${ratioLabel}` })
        } else if (effect === 'REDUCE') {
          const pnlLabel = realizedPct === null ? '' : ` ${realizedPct >= 0 ? '+' : ''}${realizedPct.toFixed(2)}%`
          pending.push({ ...common, position: side === 'long' ? 'aboveBar' : 'belowBar', shape: 'circle', color: side === 'long' ? '#86efac' : '#f87171', text: `-${priceLabel}${ratioLabel}${pnlLabel}` })
        } else if (effect === 'CLOSE') {
          const pnlLabel = tradePct === undefined ? '' : ` ${tradePct >= 0 ? '+' : ''}${tradePct.toFixed(2)}%`
          pending.push({ ...common, position: side === 'long' ? 'aboveBar' : 'belowBar', shape: side === 'long' ? 'arrowDown' : 'arrowUp', color: (trade.pnl ?? 0) > 0 ? '#22c55e' : '#ef4444', text: `${label}${priceLabel}${ratioLabel}${pnlLabel}` })
        } else {
          pending.push({ ...common, position: side === 'long' ? 'belowBar' : 'aboveBar', shape: side === 'long' ? 'arrowUp' : 'arrowDown', color: side === 'long' ? '#3b82f6' : '#f97316', text: `${label}${priceLabel}${ratioLabel}` })
        }
      })
    })
    const markerSelections = new Map<string, ChartTradeSelection>()
    const timeSelections = new Map<string, ChartTradeSelection>()
    const ambiguousTimes = new Set<string>()
    const slots = new Map<string, PendingMarker & { orders: TradeOrder[] }>()
    pending.sort((left, right) => Number(left.time) - Number(right.time)).forEach((marker) => {
      const key = `${Number(marker.time)}:${marker.position}:${marker.tradeIndex}`
      const existing = slots.get(key)
      if (existing) {
        existing.text += `, ${marker.text}`
        existing.orders.push(marker.order)
      } else {
        slots.set(key, { ...marker, orders: [marker.order] })
      }
    })
    const markers = [...slots.values()].map((slot) => {
      const marker = {
        id: slot.id,
        time: slot.time,
        position: slot.position,
        color: slot.color,
        shape: slot.shape,
        text: slot.text,
      }
      const { trade, orders } = slot
      const selection = { trade, orders }
      markerSelections.set(marker.id, selection)
      const timeKey = chartTimeKey(marker.time)
      if (timeSelections.has(timeKey) || ambiguousTimes.has(timeKey)) {
        timeSelections.delete(timeKey)
        ambiguousTimes.add(timeKey)
      } else timeSelections.set(timeKey, selection)
      return marker
    })
    if (state.markers) state.markers.setMarkers(markers)
    else state.markers = createSeriesMarkers(candles, markers)
    let suppressRangeEcho = false
    let suppressCrosshairEcho = false
    let rangeControlClaimed = false
    let crosshairEchoTimer: number | undefined
    const armRangeEchoSuppression = () => {
      suppressRangeEcho = true
    }
    const armCrosshairEchoSuppression = () => {
      suppressCrosshairEcho = true
      if (crosshairEchoTimer !== undefined) window.clearTimeout(crosshairEchoTimer)
      crosshairEchoTimer = window.setTimeout(() => { suppressCrosshairEcho = false }, 50)
    }
    const maybeLoadAdjacent = (range: VisibleTimeRange, allowLoad = true) => {
      if (typeof range.from !== 'number' || typeof range.to !== 'number') return
      const center = (Number(range.from) + Number(range.to)) / 2
      const previousCenter = lastRangeCenter.current
      lastRangeCenter.current = center
      if (!allowLoad || center === previousCenter) return
      const first = timeValue(payload.data[0]?.timestamp)
      const last = timeValue(payload.data.at(-1)?.timestamp)
      const movedLeft = previousCenter === null || center < previousCenter
      const movedRight = previousCenter === null || center > previousCenter
      if (movedLeft && payload.has_more && first !== null && Number(range.from) <= Number(first)) onNeedEarlier()
      else if (movedRight && hasNewer && last !== null && Number(range.to) >= Number(last)) onNeedNewer()
    }
    const handleRange = (range: VisibleTimeRange | null) => {
      if (!range) return
      if (suppressRangeEcho) {
        return
      }
      const visibleRange = withRangeSpan(range, panRangeSpan.current)
      lastVisibleRange.current = visibleRange
      maybeLoadAdjacent(visibleRange, rangeControlClaimed)
      syncGroup.publish(chartId, visibleRange)
    }
    const handleLogicalRange = (range: LogicalRange | null) => {
      // Timestamp ranges clamp to the first/last bars during an overshoot.
      // Logical bounds still identify which loaded edge needs another page.
      if (!range || suppressRangeEcho || !rangeControlClaimed) return
      if (range.from < 0 && payload.has_more) onNeedEarlier()
      else if (range.to > payload.data.length - 1 && hasNewer) onNeedNewer()
    }
    const handleClick = (event: MouseEventParams) => {
      const byId = typeof event.hoveredObjectId === 'string' ? markerSelections.get(event.hoveredObjectId) : undefined
      const byTime = event.time === undefined ? undefined : timeSelections.get(chartTimeKey(event.time))
      const selection = byId ?? byTime
      if (selection) onTradeSelect(selection)
    }
    const handleCrosshair = (event: MouseEventParams) => {
      if (suppressCrosshairEcho) {
        return
      }
      syncGroup.publishCrosshair(chartId, event.time ?? null)
    }
    const candlePoints = payload.data.flatMap((point) => {
      const time = timeValue(point.timestamp)
      return time === null ? [] : [{ time, close: point.close }]
    })
    const closeAtOrBefore = (time: Time) => {
      if (typeof time !== 'number') return candlePoints.find((point) => chartTimeKey(point.time) === chartTimeKey(time))?.close
      let low = 0; let high = candlePoints.length - 1; let match: number | undefined
      while (low <= high) {
        const middle = Math.floor((low + high) / 2)
        if (Number(candlePoints[middle].time) <= Number(time)) { match = candlePoints[middle].close; low = middle + 1 } else high = middle - 1
      }
      return match
    }
    const restoreRange = (range: VisibleTimeRange) => {
      if (typeof range.from !== 'number' || typeof range.to !== 'number' || timeline.length < 2
          || (Number(range.from) >= Number(timeline[0].time)
              && Number(range.to) <= Number(timeline.at(-1)!.time))) {
        instance.timeScale().setVisibleRange(range)
        return
      }
      // setVisibleRange clamps both endpoints to the first bar outside a loaded window.
      // Restore by logical coordinates there, preserving span until paging catches up.
      const atTime = (time: number) => {
        let low = 0; let high = timeline.length
        while (low < high) {
          const middle = Math.floor((low + high) / 2)
          if (Number(timeline[middle].time) < time) low = middle + 1
          else high = middle
        }
        const right = Math.max(1, Math.min(timeline.length - 1, low))
        const left = right - 1
        return left + (time - Number(timeline[left].time)) /
          (Number(timeline[right].time) - Number(timeline[left].time))
      }
      instance.timeScale().setVisibleLogicalRange({
        from: atTime(Number(range.from)), to: atTime(Number(range.to)),
      } as LogicalRange)
    }
    const loadInitialRange = !hasRegisteredRange.current
    const nextAnchor = anchorTime === null ? null : timeScale.timeToIndex(anchorTime)
    if (loadInitialRange) {
      timeScale.setVisibleLogicalRange({ from: 0, to: candleData.length * 1.08 })
      lastVisibleRange.current = timeScale.getVisibleRange()
    } else if (previousLogicalRange && previousAnchor !== null && nextAnchor !== null) {
      const shift = nextAnchor - previousAnchor
      armRangeEchoSuppression()
      timeScale.setVisibleLogicalRange({ from: previousLogicalRange.from + shift, to: previousLogicalRange.to + shift })
    } else if (lastVisibleRange.current) {
      restoreRange(lastVisibleRange.current)
    }
    instance.timeScale().subscribeVisibleTimeRangeChange(handleRange)
    instance.timeScale().subscribeVisibleLogicalRangeChange(handleLogicalRange)
    instance.subscribeClick(handleClick)
    instance.subscribeCrosshairMove(handleCrosshair)
    const claimPanControl = () => {
      suppressRangeEcho = false
      rangeControlClaimed = true
      panRangeSpan.current = numericRangeSpan(lastVisibleRange.current ?? instance.timeScale().getVisibleRange())
      handleLogicalRange(instance.timeScale().getVisibleLogicalRange())
    }
    const reclaimDragControl = (event: PointerEvent) => {
      if (event.buttons !== 0) {
        suppressRangeEcho = false
        rangeControlClaimed = true
        handleLogicalRange(instance.timeScale().getVisibleLogicalRange())
      }
    }
    const claimWheelControl = (event: WheelEvent) => {
      suppressRangeEcho = false
      rangeControlClaimed = true
      panRangeSpan.current = Math.abs(event.deltaY) > Math.abs(event.deltaX)
        ? null
        : numericRangeSpan(lastVisibleRange.current ?? instance.timeScale().getVisibleRange())
    }
    const chartElement = container.current
    chartElement.addEventListener('pointerdown', claimPanControl, true)
    chartElement.addEventListener('pointermove', reclaimDragControl, true)
    chartElement.addEventListener('wheel', claimWheelControl, { passive: true, capture: true })
    hasRegisteredRange.current = true
    const unregister = syncGroup.register(
      chartId,
      (range, loadAdjacent) => {
        if (!loadInitialRange && range === lastVisibleRange.current) return
        armRangeEchoSuppression()
        lastVisibleRange.current = range
        restoreRange(range)
        maybeLoadAdjacent(range, loadAdjacent)
      },
      (time) => {
        armCrosshairEchoSuppression()
        if (time === null) { instance.clearCrosshairPosition(); return }
        const price = closeAtOrBefore(time)
        if (price === undefined) instance.clearCrosshairPosition()
        else instance.setCrosshairPosition(price, time, candles)
      },
      loadInitialRange,
    )
    return () => {
      unregister()
      instance.timeScale().unsubscribeVisibleTimeRangeChange(handleRange)
      instance.timeScale().unsubscribeVisibleLogicalRangeChange(handleLogicalRange)
      instance.unsubscribeClick(handleClick)
      instance.unsubscribeCrosshairMove(handleCrosshair)
      chartElement.removeEventListener('pointerdown', claimPanControl, true)
      chartElement.removeEventListener('pointermove', reclaimDragControl, true)
      chartElement.removeEventListener('wheel', claimWheelControl, true)
      if (crosshairEchoTimer !== undefined) window.clearTimeout(crosshairEchoTimer)
    }
  }, [payload, chartId, syncGroup, onTradeSelect, onNeedEarlier, onNeedNewer, hasNewer, timezone, hiddenIndicators, comparison])
  useLayoutEffect(() => () => {
    retained.current?.instance.remove()
    retained.current = null
    hasRegisteredRange.current = false
    lastRangeCenter.current = null
  }, [chartId, syncGroup])
  if (payload.data.length === 0) return <div className="empty">No candles for this selection.</div>
  return <div className="chart-resize-frame" style={{ height: resize.height, width: '100%', minWidth: 0 }}>
    <div className="chart candle-chart" ref={container} aria-label={`${payload.pair} strategy chart`} />
    <ChartResizeHandle label={`Resize ${chartId} chart`} {...resize} />
  </div>
}

function ChartTradeModal({ selection, onClose, timezone }: { selection: ChartTradeSelection; onClose: () => void; timezone: DisplayTimezone }) {
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [onClose])
  return <aside className="trade-inspector" role="dialog" aria-label="Chart trade detail" aria-modal="false">
      <div className="modal-heading"><div><p className="eyebrow">Trade detail</p><h3>{selection.trade.pair} · {selection.trade.strategy_id ?? '—'}</h3></div><button type="button" aria-label="Close trade detail" onClick={onClose}>×</button></div>
      <div className="trade-summary-grid">
        <span>Side<strong>{selection.trade.side?.toUpperCase() ?? '—'}</strong></span>
        <span>R multiple<strong>{valueText(selection.trade.r_multiple, 'R')}</strong></span>
        <span>PnL<strong className={semanticTone('pnl', selection.trade.pnl)}>{valueText(selection.trade.pnl)} ({valueText(selection.trade.pnl_pct, '%')})</strong></span>
        <span>Total cost<strong>{amountText(selection.trade.total_cost)}</strong>{costSplitText(selection.trade)}</span>
      </div>
      <p className="trade-route">{entryFillLabel(selection.trade)} {priceText(selection.trade.entry_price)} ({compactTimestamp(selection.trade.entry_date, timezone)}) → {exitFillLabel(selection.trade)} {exitFillText(selection.trade)}{selection.trade.exit_date && ` (${compactTimestamp(selection.trade.exit_date, timezone)})`}</p>
      <div className="order-details">{selection.orders.map((order, index) => {
        const positionRatio = selection.trade.entry_equity && order.stake_amount !== undefined ? order.stake_amount / selection.trade.entry_equity * 100 : null
        return <div className="order-detail" key={order.order_id ?? index}>
          <strong>{order.position_effect ?? 'ORDER'} · {compactTimestamp(order.timestamp, timezone)}</strong>
          <span>Requested {priceText(order.price)} · Filled {priceText(order.avg_price)} · Amount {quantityText(order.amount)} · Position {valueText(positionRatio, '%')}</span>
          <span>Commission {amountText(order.fees)} · Slippage {amountText(order.slippage)}{typeof order.slippage === 'number' && ' (included in fill)'} · Realized PnL {valueText(order.realized_pnl)}</span>
          {order.tag && <span>Tag {order.tag}</span>}
        </div>
      })}</div>
      <div className="modal-actions"><button type="button" onClick={onClose}>Close</button></div>
    </aside>
}

function CandlePanel({ pair, strategy, syncGroup, timezone, hiddenIndicators, onToggleIndicator, onTradeSelect, comparison, columns, columnSpan, focusLayout, focused, focusRows, dragging, dropTarget, onColumnSpan, onFocus, onMoveStart, onMoveKeyDown, onMoveEnter, onMoveDrop }: {
  pair: string
  strategy: string
  syncGroup: ChartSyncGroup
  timezone: DisplayTimezone
  hiddenIndicators: ReadonlySet<string>
  onToggleIndicator: (strategy: string, name: string) => void
  onTradeSelect: (chartKey: string, selection: ChartTradeSelection) => void
  comparison: boolean
  columns: number
  columnSpan: number
  focusLayout: boolean
  focused: boolean
  focusRows: number
  dragging: boolean
  dropTarget: boolean
  onColumnSpan: (span: number) => void
  onFocus: () => void
  onMoveStart: () => void
  onMoveKeyDown: (direction: -1 | 1) => void
  onMoveEnter: () => void
  onMoveDrop: () => void
}) {
  const chartKey = `${pair}\u0000${strategy}`
  const selectTrade = useCallback((selection: ChartTradeSelection) => onTradeSelect(chartKey, selection), [chartKey, onTradeSelect])
  const panel = useRef<HTMLElement>(null)
  const requestVersion = useRef(0)
  const loadingRequest = useRef<string | null>(null)
  const loadedPages = useRef<LoadedCandlePage[]>([])
  const newerPageCursors = useRef<Array<string | null>>([])
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === 'undefined')
  const [payload, setPayload] = useState<ChartPayload | null>(null)
  const [hasNewer, setHasNewer] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback((before?: string | null, direction: 'reset' | 'older' | 'newer' = 'reset') => {
    const loadKey = `${pair}|${strategy}|${direction}|${before ?? 'latest'}`
    if (loadingRequest.current !== null) return
    loadingRequest.current = loadKey
    const version = ++requestVersion.current
    setError(null)
    const params = new URLSearchParams({ pair, strategy, limit: '1500' })
    const restoredRange = direction === 'reset' ? readVisibleRange() : null
    const initialBefore = restoredRange && typeof restoredRange.to === 'number' ? new Date(Number(restoredRange.to) * 1000).toISOString() : null
    const requestedBefore = before ?? initialBefore
    if (requestedBefore) params.set(direction === 'newer' && loadedPages.current.at(-1)?.payload.has_newer !== undefined ? 'after' : 'before', requestedBefore)
    loadJson<ChartPayload>('candles', params)
      .then((next) => {
        if (requestVersion.current !== version) return
        let pages: LoadedCandlePage[]
        if (direction === 'reset') {
          pages = [{ cursor: requestedBefore, payload: next }]
          newerPageCursors.current = requestedBefore ? [null] : []
        } else if (direction === 'older') {
          pages = [{ cursor: before ?? null, payload: next }, ...loadedPages.current]
          while (pages.length > CANDLE_WINDOW_PAGES) {
            const dropped = pages.pop()
            if (dropped) newerPageCursors.current.push(dropped.cursor)
          }
        } else {
          newerPageCursors.current.pop()
          pages = [...loadedPages.current, { cursor: before ?? null, payload: next }]
          while (pages.length > CANDLE_WINDOW_PAGES) pages.shift()
        }
        loadedPages.current = pages
        loadingRequest.current = null
        setHasNewer(pages.at(-1)!.payload.has_newer ?? newerPageCursors.current.length > 0)
        setPayload(combineCandlePages(pages))
      })
      .catch((reason: unknown) => { if (requestVersion.current === version) setError(reason instanceof Error ? reason.message : 'Chart unavailable') })
      .finally(() => { if (requestVersion.current === version) loadingRequest.current = null })
  }, [pair, strategy])
  useEffect(() => {
    if (!panel.current || typeof IntersectionObserver === 'undefined') { setVisible(true); return }
    const observer = new IntersectionObserver(([entry]) => { if (entry.isIntersecting) setVisible(true) }, { rootMargin: '500px' })
    observer.observe(panel.current)
    return () => observer.disconnect()
  }, [])
  useEffect(() => { if (visible) load() }, [load, visible])
  const loadEarlier = useCallback(() => {
    if (payload?.has_more && payload.next_before) load(payload.next_before, 'older')
  }, [load, payload])
  const loadNewer = useCallback(() => {
    if (payload?.has_newer && payload.next_after) { load(payload.next_after, 'newer'); return }
    if (newerPageCursors.current.length === 0) return
    load(newerPageCursors.current.at(-1), 'newer')
  }, [load, payload])
  const indicatorNames = payload ? [...new Set([
    ...Object.keys(payload.charts.main_plot ?? {}),
    ...Object.values(payload.charts.sub_plots ?? {}).flatMap((pane) => Object.keys(pane ?? {})),
  ])] : []
  const indicatorConfigs = new Map([
    ...Object.entries(payload?.charts.main_plot ?? {}),
    ...Object.values(payload?.charts.sub_plots ?? {}).flatMap((pane) => Object.entries(pane ?? {})),
  ])
  const strategyHiddenIndicators = useMemo(() => new Set([...hiddenIndicators].flatMap((key) => {
    const [keyStrategy, name] = key.split('\u0000', 2)
    return keyStrategy === strategy && name ? [name] : []
  })), [hiddenIndicators, strategy])
  const effectiveSpan = Math.min(columns, columnSpan)
  return (
    <section
      className={`panel strategy-panel${focused ? ' focused' : ''}${dragging ? ' dragging' : ''}${dropTarget ? ' drop-target' : ''}`}
      ref={panel}
      style={focusLayout ? (focused ? { gridRow: `2 / span ${focusRows}` } : undefined) : { gridColumn: `span ${effectiveSpan}` }}
      onPointerEnter={onMoveEnter}
      onPointerUp={onMoveDrop}
    >
      <div className="section-heading"><div><p className="eyebrow">{payload?.timeframe ?? 'Stored series'}</p><h2>{pair} · {strategy}</h2></div><div className="chart-panel-actions">
        <span>Order markers · click for details</span>
        {comparison && <button type="button" className="chart-move-handle" aria-label={`Move ${pair} · ${strategy} chart`} onPointerDown={(event) => { event.preventDefault(); onMoveStart() }} onKeyDown={(event) => {
          if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') { event.preventDefault(); onMoveKeyDown(-1) }
          if (event.key === 'ArrowRight' || event.key === 'ArrowDown') { event.preventDefault(); onMoveKeyDown(1) }
        }}>⠿</button>}
        {comparison && <button type="button" className={focused ? 'active' : ''} aria-label={`Focus ${pair} · ${strategy} chart`} aria-pressed={focused} onClick={onFocus}>Focus</button>}
      </div></div>
      {!visible ? <div className="empty">Chart loads when it approaches the viewport.</div> : error ? <div className="empty error"><span>{error}</span><button type="button" className="retry" onClick={() => load()}>Retry chart</button></div> : !payload ? <div className="empty">Loading chart…</div> : <>
        {Object.entries(payload.indicator_unavailable ?? {}).length > 0 && <p role="status">{Object.entries(payload.indicator_unavailable ?? {}).map(([name, reason]) => `${name}: ${reason}`).join(' · ')}</p>}
        <div className="chart-meta">
          <div className="chart-stats">{payload.trade_summary.trade_count.toLocaleString()} {payload.trade_summary.trade_count === 1 ? 'trade' : 'trades'} · {valueText(payload.trade_summary.win_rate_pct, '%')} win · {valueText(payload.trade_summary.total_pnl)} PnL ({valueText(payload.trade_summary.total_pnl_pct, '%')})</div>
          {indicatorNames.length > 0 && <div className="indicator-toggles" aria-label={`${pair} indicators`}>{indicatorNames.map((name) => {
            const visible = !strategyHiddenIndicators.has(name)
            const color = indicatorConfigs.get(name)?.color ?? '#ef4444'
            return <button type="button" title={payload.indicator_unavailable?.[name]} disabled={Boolean(payload.indicator_unavailable?.[name])} aria-label={`Toggle indicator ${name}`} aria-pressed={visible} className={visible ? 'active' : ''} onClick={() => onToggleIndicator(strategy, name)} key={name}><span style={{ backgroundColor: color }} />{name}</button>
          })}</div>}
        </div>
        <CandleChart payload={payload} chartId={`${pair}-${strategy}`} syncGroup={syncGroup} onTradeSelect={selectTrade} onNeedEarlier={loadEarlier} onNeedNewer={loadNewer} hasNewer={hasNewer} timezone={timezone} hiddenIndicators={strategyHiddenIndicators} comparison={comparison} />
      </>}
      {comparison && !focusLayout && <ChartWidthHandle label={`Resize ${pair} · ${strategy} chart width`} span={effectiveSpan} columns={columns} onSpan={onColumnSpan} />}
    </section>
  )
}

function StrategyTab({ manifest, pairs, strategies, timezone }: { manifest: Manifest; pairs: string[]; strategies: string[]; timezone: DisplayTimezone }) {
  const syncGroup = useMemo(() => createChartSyncGroup(readVisibleRange()), [])
  const [hiddenIndicators, setHiddenIndicators] = useState<Set<string>>(() => new Set())
  const [columns, setColumns] = useState<1 | 2 | 3 | 4>(2)
  const [chartOrder, setChartOrder] = useState<string[]>([])
  const [columnSpans, setColumnSpans] = useState<Record<string, number>>({})
  const [focusedChart, setFocusedChart] = useState<string | null>(null)
  const [draggedChart, setDraggedChart] = useState<string | null>(null)
  const [dropTargetChart, setDropTargetChart] = useState<string | null>(null)
  const [tradeSelection, setTradeSelection] = useState<{ chartKey: string; selection: ChartTradeSelection } | null>(null)
  useEffect(() => {
    const stopMove = () => {
      setDraggedChart(null)
      setDropTargetChart(null)
    }
    window.addEventListener('pointerup', stopMove)
    return () => window.removeEventListener('pointerup', stopMove)
  }, [])
  const combinations = (manifest.pair_strategies ?? []).filter(({ pair, strategy }) =>
    (pairs.length === 0 || pairs.includes(pair)) && (strategies.length === 0 || strategies.includes(strategy)),
  )
  const activeChartKeys = new Set(combinations.map(({ pair, strategy }) => `${pair}\u0000${strategy}`))
  const activeChartKeySignature = [...activeChartKeys].join('\u0001')
  const [observedChartKeySignature, setObservedChartKeySignature] = useState(activeChartKeySignature)
  if (activeChartKeySignature !== observedChartKeySignature) {
    setObservedChartKeySignature(activeChartKeySignature)
    if (tradeSelection && !activeChartKeys.has(tradeSelection.chartKey)) setTradeSelection(null)
  }
  const selectTrade = useCallback((chartKey: string, selection: ChartTradeSelection) => {
    setTradeSelection({ chartKey, selection })
  }, [])
  if (combinations.length === 0) return <main><div className="empty">No stored chart matches this selection.</div></main>
  const comparison = combinations.length > 1
  const keyOf = ({ pair, strategy }: { pair: string; strategy: string }) => `${pair}\u0000${strategy}`
  const byKey = new Map(combinations.map((combination) => [keyOf(combination), combination]))
  const orderedCombinations = [
    ...chartOrder.flatMap((key) => byKey.has(key) ? [byKey.get(key)!] : []),
    ...combinations.filter((combination) => !chartOrder.includes(keyOf(combination))),
  ]
  const activeFocus = focusedChart !== null && byKey.has(focusedChart) ? focusedChart : null
  const toggleIndicator = (strategy: string, name: string) => setHiddenIndicators((current) => {
    const key = `${strategy}\u0000${name}`
    const next = new Set(current)
    if (next.has(key)) next.delete(key); else next.add(key)
    return next
  })
  const dropChart = (target: string, source: string | null) => {
    if (source === null || source === target || !byKey.has(source)) return
    const current = orderedCombinations.map(keyOf).filter((key) => key !== source)
    current.splice(current.indexOf(target), 0, source)
    setChartOrder(current)
    setDraggedChart(null)
    setDropTargetChart(null)
  }
  const moveChart = (key: string, direction: -1 | 1) => {
    const current = orderedCombinations.map(keyOf)
    const from = current.indexOf(key)
    const to = Math.max(0, Math.min(current.length - 1, from + direction))
    if (from === to) return
    current.splice(to, 0, current.splice(from, 1)[0])
    setChartOrder(current)
  }
  return <main className={`strategy-grid columns-${columns}${comparison ? ' comparison' : ''}${activeFocus ? ' focus-layout' : ''}`}>
    <div className="comparison-status">
      <div><strong>{comparison ? `Comparing ${combinations.length} charts` : 'Single chart'}</strong><span>Time and crosshair synchronized · indicators shared within strategy</span></div>
      {comparison && <div className="chart-column-picker" role="group" aria-label="Chart columns">
        {([1, 2, 3, 4] as const).map((count) => <button
          type="button"
          aria-label={`${count} ${count === 1 ? 'column' : 'columns'}`}
          aria-pressed={columns === count}
          onClick={() => setColumns(count)}
          key={count}
        >{count}</button>)}
      </div>}
    </div>
    {orderedCombinations.map(({ pair, strategy }) => {
      const key = `${pair}\u0000${strategy}`
      return <CandlePanel
        pair={pair}
        strategy={strategy}
        syncGroup={syncGroup}
        timezone={timezone}
        hiddenIndicators={hiddenIndicators}
        onToggleIndicator={toggleIndicator}
        onTradeSelect={selectTrade}
        comparison={comparison}
        columns={columns}
        columnSpan={columnSpans[key] ?? 1}
        focusLayout={activeFocus !== null}
        focused={activeFocus === key}
        focusRows={Math.max(1, combinations.length - 1)}
        dragging={draggedChart === key}
        dropTarget={dropTargetChart === key && draggedChart !== key}
        onColumnSpan={(span) => setColumnSpans((current) => ({ ...current, [key]: span }))}
        onFocus={() => setFocusedChart((current) => current === key ? null : key)}
        onMoveStart={() => setDraggedChart(key)}
        onMoveKeyDown={(direction) => moveChart(key, direction)}
        onMoveEnter={() => { if (draggedChart !== null) setDropTargetChart(key) }}
        onMoveDrop={() => dropChart(key, draggedChart)}
        key={key}
      />
    })}
    {tradeSelection && byKey.has(tradeSelection.chartKey) && <ChartTradeModal selection={tradeSelection.selection} onClose={() => setTradeSelection(null)} timezone={timezone} />}
  </main>
}

function MddChart({ payload, timezone, focusPeriod, resetKey }: {
  payload: MddPayload
  timezone: DisplayTimezone
  focusPeriod: MddPeriod | null
  resetKey: number
}) {
  const container = useRef<HTMLDivElement>(null)
  const chart = useRef<ReturnType<typeof createChart> | null>(null)
  const resize = useResizableChartHeight(380)
  useEffect(() => {
    if (!container.current || payload.points.length === 0) return
    const instance = createChart(container.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: '#0E1830' }, textColor: '#9ca3af' },
      localization: { timeFormatter: (time: Time) => chartTimeText(time, timezone) },
      grid: { vertLines: { color: '#1f2937' }, horzLines: { color: '#1f2937' } },
      timeScale: { minBarSpacing: 0.001, lockVisibleTimeRangeOnResize: true, timeVisible: true, borderColor: '#374151', tickMarkFormatter: (time: Time, type: TickMarkType) => chartTickText(time, type, timezone) },
    })
    const hwm = instance.addSeries(LineSeries, {
      color: '#fbbf24', lineWidth: 1, title: 'HWM', lastValueVisible: false, priceLineVisible: false,
    }, 0)
    hwm.setData(payload.points.flatMap((point) => {
      const time = timeValue(point.timestamp)
      return time === null || point.hwm === undefined ? [] : [{ time, value: point.hwm }]
    }))
    const asset = instance.addSeries(LineSeries, {
      color: '#8CC8FF',
      lineWidth: 2,
      lineType: payload.mode === 'trade' || payload.basis === 'closed_trade_net_contribution' ? LineType.WithSteps : LineType.Simple,
    }, 0)
    asset.setData(payload.points.flatMap((point) => {
      const time = timeValue(point.timestamp)
      return time === null ? [] : [{ time, value: point.value }]
    }))
    const drawdown = instance.addSeries(AreaSeries, { lineColor: '#fb7185', topColor: 'rgba(251,113,133,.05)', bottomColor: 'rgba(251,113,133,.35)', lineWidth: 2 }, 1)
    drawdown.setData(payload.points.flatMap((point) => {
      const time = timeValue(point.timestamp)
      return time === null ? [] : [{ time, value: point.drawdown_pct }]
    }))
    const markedPeriods = focusPeriod ? [focusPeriod] : [...payload.periods].sort((a, b) => a.drawdown_pct - b.drawdown_pct).slice(0, 3)
    const periodMarkers = markedPeriods.flatMap((period, index) => [
      { id: `mdd-${index}-peak`, time: timeValue(period.start), position: 'aboveBar' as const, color: '#fbbf24', shape: 'circle' as const, text: index === 0 ? 'Peak' : '' },
      { id: `mdd-${index}-trough`, time: timeValue(period.trough), position: 'belowBar' as const, color: '#fb7185', shape: 'arrowUp' as const, text: index === 0 ? 'Trough' : '' },
      ...(period.recovery ? [{ id: `mdd-${index}-recovery`, time: timeValue(period.recovery), position: 'aboveBar' as const, color: '#4ade80', shape: 'circle' as const, text: index === 0 ? 'Recovery' : '' }] : []),
    ]).filter((marker): marker is typeof marker & { time: UTCTimestamp } => marker.time !== null)
      .sort((left, right) => Number(left.time) - Number(right.time))
    createSeriesMarkers(asset, periodMarkers)
    const element = container.current
    const recordRange = (range: { from: Time; to: Time } | null) => {
      if (!range) return
      element.dataset.visibleFrom = String(range.from)
      element.dataset.visibleTo = String(range.to)
    }
    instance.timeScale().subscribeVisibleTimeRangeChange(recordRange)
    instance.timeScale().fitContent()
    recordRange(instance.timeScale().getVisibleRange())
    chart.current = instance
    return () => {
      chart.current = null
      instance.timeScale().unsubscribeVisibleTimeRangeChange(recordRange)
      instance.remove()
    }
  }, [payload, timezone, focusPeriod, resetKey])
  useEffect(() => {
    if (!chart.current || !focusPeriod) return
    const from = timeValue(focusPeriod.start)
    const to = timeValue(focusPeriod.recovery ?? payload.points.at(-1)?.timestamp ?? focusPeriod.trough)
    if (from !== null && to !== null) chart.current.timeScale().setVisibleRange({ from, to })
  }, [focusPeriod, payload])
  if (payload.points.length === 0) return <div className="empty">No drawdown data for this selection.</div>
  return <div className="chart-resize-frame" style={{ height: resize.height, width: '100%', minWidth: 0 }}>
    <div className="chart mdd-chart" ref={container} aria-label="Asset value and drawdown chart" />
    <ChartResizeHandle label="Resize MDD chart" {...resize} />
  </div>
}

type MddSortKey = 'start' | 'trough' | 'recovery' | 'drawdown_pct' | 'duration_days'

function MddPeriodsTable({ periods, timezone, onSelect }: { periods: MddPeriod[]; timezone: DisplayTimezone; onSelect: (period: MddPeriod) => void }) {
  const [sort, setSort] = useState<{ key: MddSortKey; direction: 'asc' | 'desc' }>({ key: 'drawdown_pct', direction: 'asc' })
  const sorted = [...periods].sort((left, right) => {
    const leftValue = left[sort.key] ?? ''
    const rightValue = right[sort.key] ?? ''
    const comparison = typeof leftValue === 'number' && typeof rightValue === 'number'
      ? leftValue - rightValue
      : String(leftValue).localeCompare(String(rightValue))
    return sort.direction === 'asc' ? comparison : -comparison
  })
  const toggle = (key: MddSortKey) => setSort((current) => ({
    key,
    direction: current.key === key && current.direction === 'desc' ? 'asc' : 'desc',
  }))
  const header = (label: string, key: MddSortKey, accessible: string) => <button type="button" aria-label={`Sort by ${accessible}`} onClick={() => toggle(key)}>{label}{sort.key === key ? (sort.direction === 'asc' ? ' ↑' : ' ↓') : ''}</button>
  return <div className="table-wrap compact mdd-periods"><table><thead><tr>
    <th>Range</th><th>{header('Peak', 'start', 'peak')}</th><th>{header('Trough', 'trough', 'trough')}</th><th>{header('Recovery', 'recovery', 'recovery')}</th><th>{header('Drawdown', 'drawdown_pct', 'drawdown')}</th><th>{header('Duration', 'duration_days', 'duration')}</th>
  </tr></thead><tbody>{sorted.map((item) => <tr key={`${item.start}-${item.trough}`}><td><button type="button" className="view-range" aria-label={`View MDD period ${item.start}`} onClick={() => onSelect(item)}>View</button></td><td>{compactTimestamp(item.start, timezone)}</td><td>{compactTimestamp(item.trough, timezone)}</td><td>{item.recovery ? compactTimestamp(item.recovery, timezone) : 'Unrecovered'}</td><td className={semanticTone('mdd', item.drawdown_pct)}>{valueText(item.drawdown_pct, '%')}</td><td>{valueText(item.duration_days, ' days')}</td></tr>)}</tbody></table></div>
}

function MddSection({ pairs, strategies, timezone }: {
  pairs: string[]
  strategies: string[]
  timezone: DisplayTimezone
}) {
  const [mode, setMode] = useState('equity')
  const [resolution, setResolution] = useState('auto')
  const [resetKey, setResetKey] = useState(0)
  const [retry, setRetry] = useState(0)
  const [focus, setFocus] = useState<{ key: string; period: MddPeriod } | null>(null)
  const filterKey = useMemo(() => filterParams(pairs, strategies).toString(), [pairs, strategies])
  const requestKey = `${filterKey}|${mode}|${resolution}|${retry}`
  const [result, setResult] = useState<{ key: string; payload: MddPayload } | null>(null)
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null)
  useEffect(() => {
    let active = true
    const params = filterParams(pairs, strategies)
    params.set('mode', mode); params.set('resolution', resolution)
    loadJson<MddPayload>('mdd', params)
      .then((next) => { if (active) { setFailure(null); setResult({ key: requestKey, payload: next }) } })
      .catch((reason: unknown) => { if (active) setFailure({ key: requestKey, message: reason instanceof Error ? reason.message : 'MDD unavailable' }) })
    return () => { active = false }
  }, [requestKey]) // eslint-disable-line react-hooks/exhaustive-deps
  const error = failure?.key === requestKey ? failure.message : null
  const pending = error === null && result !== null && result.key !== requestKey
  const payload = error ? null : result?.payload ?? null
  return <section className={`panel mdd-panel${pending ? ' pending' : ''}`} aria-busy={pending}>
    <div className="section-heading"><div><p className="eyebrow">Risk</p><h2>MDD Analysis</h2></div>
      <div className="controls">
        <button type="button" className="view-range" onClick={() => { setFocus(null); setResetKey((value) => value + 1) }}>Full range</button><label>MDD mode<select aria-label="MDD mode" value={mode} onChange={(event) => setMode(event.target.value)}><option value="equity">Equity</option><option value="lowest">Lowest</option><option value="trade">Trade</option></select></label>
        <label>Resolution<select aria-label="Resolution" value={resolution} onChange={(event) => setResolution(event.target.value)}><option value="auto">Auto</option><option value="raw">Raw</option><option value="1h">1 hour</option><option value="1d">1 day</option><option value="1w">1 week</option><option value="1m">1 month</option><option value="1y">1 year</option></select></label>
      </div>
    </div>
    <p role="status">{payload?.reason}</p><div className="mdd-summary"><span>Max drawdown</span><strong className={semanticTone('mdd', payload?.max_drawdown_pct)}>{valueText(payload?.max_drawdown_pct, '%')}</strong><small>{payload?.resolution ?? resolution} · worst point preserved · markers: worst 3 or selected episode</small></div>
    <div className="mdd-body">{error ? <div className="empty error"><span>{error}</span><button type="button" className="retry" onClick={() => { setFailure(null); setRetry((value) => value + 1) }}>Retry MDD</button></div> : payload ? <>
      <MddChart payload={payload} timezone={timezone} resetKey={resetKey} focusPeriod={focus?.key === requestKey ? focus.period : null} />
      {payload.periods.length > 0 && <MddPeriodsTable periods={payload.periods} timezone={timezone} onSelect={(selected) => setFocus({ key: requestKey, period: selected })} />}
    </> : <div className="empty">Loading MDD…</div>}</div>
  </section>
}

function filterParams(pairs: string[], strategies: string[]): URLSearchParams {
  const params = new URLSearchParams()
  if (pairs.length) params.set('pairs', pairs.join(','))
  if (strategies.length) params.set('strategies', strategies.join(','))
  return params
}

function Overview({ data, period, onPeriod, tradePage, onTradePage, timezone, pairs, strategies, onViewChart }: { onViewChart: (trade: Trade) => void; data: ReportData; period: string; onPeriod: (value: string) => void; tradePage: number; onTradePage: (value: number) => void; timezone: DisplayTimezone; pairs: string[]; strategies: string[] }) {
  const filtered = data.summary.curve_basis === 'canonical_account' ? false : pairs.length > 0 || strategies.length > 0
  const matchingCharts = (data.manifest.pair_strategies ?? []).filter(({ pair, strategy }) =>
    (pairs.length === 0 || pairs.includes(pair)) && (strategies.length === 0 || strategies.includes(strategy)),
  ).length
  const scopePart = (values: string[], singular: string, plural: string) => values.length === 0 ? `All ${plural}` : `${values.length} ${values.length === 1 ? singular : plural}`
  return <main>
    <section className={`scope-context${filtered ? ' filtered' : ''}`} aria-label="Active report scope">
      <strong>{filtered ? 'Selected trade ledger' : 'Canonical portfolio'}</strong>
      <span>{scopePart(pairs, 'pair', 'pairs')} · {scopePart(strategies, 'strategy', 'strategies')} · {matchingCharts} matching {matchingCharts === 1 ? 'chart' : 'charts'}</span>
      {filtered && <small>Selected completed-trade net PnL contributes to the original initial cash at final exits. Contribution ROI/CAGR/MDD are not an independent strategy backtest.</small>}
    </section>
    <div className="overview-ledger">
      <PerformanceSummary summary={data.summary} />
      <YearlyPerformance rows={data.yearlyPeriods} />
    </div>
    <AttributionPerformance summary={data.summary} />
    <PeriodTable rows={data.periods} period={period} onPeriod={onPeriod} />
    <MddSection pairs={pairs} strategies={strategies} timezone={timezone} />
    <section className="panel trades-panel"><div className="section-heading"><div><p className="eyebrow">Execution</p><h2>Trades (net PnL)</h2></div><span>{data.tradeTotal.toLocaleString()} records</span></div><TradesTable trades={data.trades} timezone={timezone} onViewChart={onViewChart} />{data.tradeTotal > 25 && <div className="pagination"><button type="button" aria-label="Previous trade page" disabled={tradePage === 0} onClick={() => onTradePage(tradePage - 1)}>Previous</button><span>{tradePage * 25 + 1}–{Math.min((tradePage + 1) * 25, data.tradeTotal)} / {data.tradeTotal}</span><button type="button" aria-label="Next trade page" disabled={(tradePage + 1) * 25 >= data.tradeTotal} onClick={() => onTradePage(tradePage + 1)}>Next</button></div>}</section>
    <section className="panel" aria-label="Accounting and availability"><p>{String(data.summary.accounting ?? '')}</p><p>{data.manifest.chart_support}</p><p>Period trade statistics count closed trades. Yearly risk follows the calendar equity path. Per-side account returns and missing marks carry reasons; blank cells do not mean zero. Gross average return and R retain original account context.</p><details><summary>Unavailable metrics and reasons</summary><ul>{Object.entries((data.summary.availability ?? {}) as Record<string, { state: string; reason?: string }>).filter(([, metric]) => metric.state !== 'present').map(([name, metric]) => <li key={name}>{name}: {metric.state} — {metric.reason}</li>)}</ul></details></section>
  </main>
}

function readSelection(key: string): string[] {
  return new URLSearchParams(window.location.search).get(key)?.split(',').filter(Boolean) ?? []
}

function readTab(): Tab {
  const value = new URLSearchParams(window.location.search).get('tab')
  return value === 'strategy' ? value : 'overview'
}

function readTimezone(): DisplayTimezone {
  return new URLSearchParams(window.location.search).get('tz') === 'Asia/Seoul' ? 'Asia/Seoul' : 'UTC'
}

export default function App() {
  const [manifest, setManifest] = useState<Manifest | null>(null)
  const [summary, setSummary] = useState<Summary | null>(null)
  const [trades, setTrades] = useState<Trade[]>([])
  const [tradeTotal, setTradeTotal] = useState(0)
  const [tradePage, setTradePage] = useState(0)
  const [periodResult, setPeriodResult] = useState<{ period: string; rows: PeriodRow[] }>({ period: '', rows: [] })
  const [yearlyPeriods, setYearlyPeriods] = useState<PeriodRow[]>([])
  const [period, setPeriod] = useState('monthly')
  const [pairs, setPairs] = useState<string[]>(() => readSelection('pairs'))
  const [strategies, setStrategies] = useState<string[]>(() => readSelection('strategies'))
  const [committedScope, setCommittedScope] = useState(() => ({ pairs, strategies, period: 'monthly', tradePage: 0 }))
  const [tab, setTab] = useState<Tab>(() => readTab())
  const [timezone, setTimezone] = useState<DisplayTimezone>(() => readTimezone())
  const [error, setError] = useState<string | null>(null)
  const [updating, setUpdating] = useState(false)
  const [retry, setRetry] = useState(0)
  const queryKey = useMemo(() => filterParams(pairs, strategies).toString(), [pairs, strategies])
  useEffect(() => {
    let active = true
    loadJson<Manifest>('manifest')
      .then((nextManifest) => { if (active) setManifest(nextManifest) })
      .catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : 'Unknown report error') })
    return () => { active = false }
  }, [retry])

  useEffect(() => {
    let active = true
    const params = filterParams(pairs, strategies)
    const periodParams = new URLSearchParams(params); periodParams.set('period', period)
    const tradeParams = new URLSearchParams(params); tradeParams.set('limit', '25'); tradeParams.set('offset', String(tradePage * 25))
    Promise.all([loadJson<Summary>('summary', params), loadJson<Page<Trade>>('trades', tradeParams), loadJson<PeriodRow[]>('periods', periodParams), loadJson<PeriodRow[]>('yearly-detail', params)])
      .then(([nextSummary, nextTrades, nextPeriods, nextYearlyPeriods]) => { if (active) { setSummary(nextSummary); setTrades(nextTrades.data); setTradeTotal(nextTrades.total); setPeriodResult({ period, rows: nextPeriods }); setYearlyPeriods(nextYearlyPeriods); setCommittedScope({ pairs: [...pairs], strategies: [...strategies], period, tradePage }); setUpdating(false) } })
      .catch((reason: unknown) => { if (active) { setUpdating(false); setError(reason instanceof Error ? reason.message : 'Unknown report error') } })
    return () => { active = false }
  }, [queryKey, period, tradePage, retry]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const url = new URL(window.location.href)
    url.searchParams.delete('pairs'); url.searchParams.delete('strategies')
    filterParams(pairs, strategies).forEach((value, key) => url.searchParams.set(key, value))
    if (tab === 'overview') url.searchParams.delete('tab'); else url.searchParams.set('tab', tab)
    if (timezone === 'UTC') url.searchParams.delete('tz'); else url.searchParams.set('tz', timezone)
    window.history.replaceState(null, '', url)
  }, [queryKey, tab, timezone]) // eslint-disable-line react-hooks/exhaustive-deps

  if (error) return <div className="state error" role="alert"><strong>Could not load report</strong><span>{error}</span><button type="button" className="retry" onClick={() => { setError(null); setSummary(null); setRetry((value) => value + 1) }}>Retry report</button></div>
  if (!manifest || !summary) return <div className="state loading" role="status"><span className="spinner" />Loading report…</div>
  const displayedPeriod = committedScope.period
  const data = { manifest, summary, trades, tradeTotal, periods: periodResult.rows, yearlyPeriods }
  const tabs: Array<[Tab, string]> = [['overview', 'Overview'], ['strategy', 'Strategy Chart']]
  return <div className="app-shell">
    <header><div className="brand"><img className="logo" src={reportLogo} alt="ohlryn" /></div><div className="run-identity"><div><span>Run</span><strong>{manifest.run_id}</strong></div><div><span>Engine</span><strong>{manifest.engine}</strong></div><div><span>Period</span><strong>{compactTimestamp(manifest.start_date, timezone)} — {compactTimestamp(manifest.end_date, timezone)}</strong></div></div></header>
    <nav className="tabs" role="tablist">{tabs.map(([value, label]) => <button type="button" role="tab" aria-selected={tab === value} className={tab === value ? 'active' : ''} onClick={() => setTab(value)} key={value}>{label}</button>)}<a className="export" href={apiUrl('export', filterParams(pairs, strategies))} download>Export report JSON</a></nav>
    <div className="filter-bar"><FilterGroup label="Pairs" options={manifest.pairs ?? []} selected={pairs} onChange={(next) => { setUpdating(true); setError(null); setTradePage(0); setPairs(next) }} /><FilterGroup label="Strategies" options={manifest.strategies ?? []} selected={strategies} onChange={(next) => { setUpdating(true); setError(null); setTradePage(0); setStrategies(next) }} /><label className="timezone-control">Timezone<select aria-label="Display timezone" value={timezone} onChange={(event) => setTimezone(event.target.value as DisplayTimezone)}><option value="UTC">UTC</option><option value="Asia/Seoul">KST</option></select></label></div>
    {tab === 'overview' && <>
      {updating && <div className="report-updating" role="status" aria-label="Updating report"><span className="spinner" />Updating</div>}
      <Overview onViewChart={(trade) => {
        const url = new URL(window.location.href)
        const opened = Date.parse(trade.entry_date ?? '') / 1000
        const closed = Date.parse(trade.exit_date ?? trade.entry_date ?? '') / 1000
        if (Number.isFinite(opened)) {
          url.searchParams.set('from', String(opened - 86400))
          url.searchParams.set('to', String((Number.isFinite(closed) ? closed : opened) + 86400))
          window.history.replaceState(null, '', url)
        }
        setPairs(trade.pair ? [trade.pair] : []); setStrategies(trade.strategy_id ? [trade.strategy_id] : []); setTradePage(0); setTab('strategy')
      }} data={data} period={displayedPeriod} onPeriod={(next) => { setUpdating(true); setPeriod(next) }} tradePage={committedScope.tradePage} onTradePage={(next) => { setUpdating(true); setTradePage(next) }} timezone={timezone} pairs={committedScope.pairs} strategies={committedScope.strategies} />
    </>}
    {tab === 'strategy' && <StrategyTab manifest={manifest} pairs={pairs} strategies={strategies} timezone={timezone} />}
  </div>
}
