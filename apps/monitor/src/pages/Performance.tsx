import { ArrowLeft, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { PerformanceChart } from '../components/PerformanceChart'
import { fetchPerformance, fetchRuntimeMonitor } from '../services/observationApi'
import { useConnectionStore } from '../store/connectionStore'
import type { LivePerformance, ObservationValue, RuntimeMonitorSnapshot } from '../types/observation'
import { formatNumber, formatObservation, formatTimestamp } from '../utils/format'

export const Performance = () => {
  const { connectionId } = useParams<{ connectionId: string }>()
  const navigate = useNavigate()
  const connection = useConnectionStore((state) =>
    state.connections.find((item) => item.id === connectionId),
  )
  const [result, setResult] = useState<ObservationValue<LivePerformance> | null>(null)
  const [monitorResult, setMonitorResult] = useState<ObservationValue<RuntimeMonitorSnapshot> | null>(null)
  const [monitorError, setMonitorError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (!connection) return
      setLoading(true)
      setError(null)
      setMonitorError(null)
      try {
        const [performance, market] = await Promise.all([
          fetchPerformance(connection, signal),
          fetchRuntimeMonitor(connection, signal).catch((caught: unknown) => {
            if (!signal?.aborted) {
              setMonitorError(caught instanceof Error ? caught.message : 'Account observation request failed')
            }
            return null
          }),
        ])
        setResult(performance)
        setMonitorResult(market)
      } catch (caught) {
        if (!signal?.aborted) setError(caught instanceof Error ? caught.message : 'Performance request failed')
      } finally {
        if (!signal?.aborted) setLoading(false)
      }
    },
    [connection],
  )

  useEffect(() => {
    const controller = new AbortController()
    if (connection) {
      void Promise.all([
        fetchPerformance(connection, controller.signal),
        fetchRuntimeMonitor(connection, controller.signal).catch((caught: unknown) => {
          if (!controller.signal.aborted) {
            setMonitorError(caught instanceof Error ? caught.message : 'Account observation request failed')
          }
          return null
        }),
      ])
        .then(([performance, market]) => {
          setResult(performance)
          setMonitorResult(market)
        })
        .catch((caught: unknown) => {
          if (!controller.signal.aborted) {
            setError(caught instanceof Error ? caught.message : 'Performance request failed')
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoading(false)
        })
    }
    return () => controller.abort()
  }, [connection])

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>
  const value = result?.value
  const monitor = monitorResult?.value

  return (
    <main className="mx-auto max-w-7xl p-6 md:p-8">
      <button onClick={() => navigate(`/bots/${connection.id}`)} className="mb-5 flex items-center gap-2 text-sm text-gray-500 hover:text-white">
        <ArrowLeft className="h-4 w-4" /> Back to {connection.name}
      </button>
      <header className="mb-7 flex items-start justify-between gap-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-400">Account performance</p>
          <h1 className="mt-1 text-3xl font-bold">Performance</h1>
          <p className="mt-2 text-sm text-gray-500">Shared capital across all strategies on {connection.name}</p>
        </div>
        <button aria-label="Refresh performance" onClick={() => void load()} className="rounded-lg border border-border-subtle bg-surface-elevated p-2 text-gray-400 hover:text-white">
          <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
        </button>
      </header>

      {error ? (
        <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{error}</div>
      ) : !result ? (
        <div className="rounded-xl border border-border-subtle bg-surface p-8 text-center text-sm text-gray-500">Loading performance…</div>
      ) : result.availability !== 'available' || !value ? (
        <AvailabilityNotice label="Performance" observation={result} />
      ) : (
        <div className="space-y-6">
          {monitorError ? (
            <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{monitorError}</div>
          ) : monitorResult && (monitorResult.availability !== 'available' || !monitor) ? (
            <AvailabilityNotice label="Account and market observation" observation={monitorResult} />
          ) : monitor ? (
            <section className="grid gap-4 lg:grid-cols-[2fr_3fr]">
              {monitor.account.availability === 'available' && monitor.account.value ? (
                <div className="rounded-xl border border-border-subtle bg-surface p-5">
                  <h2 className="font-bold">Account</h2>
                  <dl className="mt-4 grid grid-cols-2 gap-4 text-sm">
                    <AccountMetric label="Total equity" value={monitor.account.value.total_equity} currency={monitor.account.value.currency} />
                    <AccountMetric label="Wallet" value={monitor.account.value.wallet_balance} currency={monitor.account.value.currency} />
                    <AccountMetric label="Free" value={monitor.account.value.free} currency={monitor.account.value.currency} />
                    <AccountMetric label="Used" value={monitor.account.value.used} currency={monitor.account.value.currency} />
                    <AccountMetric label="Unrealized P&L" value={monitor.account.value.unrealized_pnl} currency={monitor.account.value.currency} />
                  </dl>
                </div>
              ) : <AvailabilityNotice label="Account" observation={monitor.account} />}
              <div className="rounded-xl border border-border-subtle bg-surface p-5">
                <h2 className="font-bold">Deposits &amp; withdrawals</h2>
                {monitor.cash_flows.availability === 'available' && monitor.cash_flows.value ? (
                  <div className="mt-3 space-y-2">
                    {monitor.cash_flows.value.flows.length === 0 ? <p className="py-5 text-sm text-gray-500">No cash flow in the observed window.</p> : monitor.cash_flows.value.flows.map((flow) => <div key={flow.event_id} className="flex items-center justify-between gap-3 border-t border-border-subtle py-2 text-sm"><div><span className={flow.kind === 'deposit' ? 'text-emerald-400' : 'text-amber-400'}>{flow.kind}</span><p className="text-xs text-gray-600">{formatTimestamp(flow.event_time)}</p></div><span className="font-mono">{flow.kind === 'deposit' ? '+' : '-'}{formatNumber(flow.amount, 2)} {flow.asset}</span></div>)}
                    <p className="pt-2 text-[10px] text-gray-600">Observed {formatTimestamp(monitor.cash_flows.value.observed_from)} – {formatTimestamp(monitor.cash_flows.value.observed_to)}</p>
                  </div>
                ) : <div className="mt-3"><AvailabilityNotice label="Cash-flow history" observation={monitor.cash_flows} /></div>}
              </div>
            </section>
          ) : null}
          <section className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <Metric label="Net realized P&L" value={formatObservation(value.net_realized_pnl, (amount) => formatNumber(amount, 2))} />
            <Metric label="Gross realized P&L" value={formatNumber(value.gross_realized_pnl, 2)} />
            <Metric label="Win rate" value={value.win_rate === null ? '—' : `${formatNumber(value.win_rate, 1)}%`} />
            <Metric label="Closed / open" value={`${value.closed_trade_count} / ${value.open_trade_count}`} />
            <Metric label="Return on observed baseline" value={formatObservation(value.return_on_baseline, (amount) => `${formatNumber(amount, 2)}%`)} />
          </section>
          <section className="rounded-xl border border-border-subtle bg-surface p-5">
            <div className="mb-4 flex items-baseline justify-between gap-3">
              <h2 className="font-bold">Cumulative realized P&L</h2>
              <span className="text-xs text-gray-600">Net when reconciled; otherwise gross</span>
            </div>
            <PerformanceChart points={value.cumulative} />
          </section>
          <section className="grid gap-6 lg:grid-cols-2">
            <BreakdownTable title="By strategy" rows={value.per_strategy} keyField="strategy_id" />
            <BreakdownTable title="By instrument" rows={value.per_instrument} keyField="instrument_id" />
          </section>
          <section className="overflow-hidden rounded-xl border border-border-subtle bg-surface">
            <h2 className="border-b border-border-subtle px-4 py-3 font-bold">Daily realized return</h2>
            {value.daily.length === 0 ? <p className="p-8 text-center text-sm text-gray-500">No realized periods recorded.</p> : <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead className="bg-surface-elevated text-xs uppercase text-gray-600"><tr><th className="px-4 py-2">Period</th><th className="px-4 py-2">Trades</th><th className="px-4 py-2 text-right">Gross</th><th className="px-4 py-2 text-right">Net</th></tr></thead><tbody>{value.daily.map((period) => <tr key={period.period} className="border-t border-border-subtle"><td className="px-4 py-3">{period.period}</td><td className="px-4 py-3 text-gray-400">{period.trade_count}</td><td className="px-4 py-3 text-right font-mono">{formatNumber(period.gross_realized_pnl, 2)}</td><td className="px-4 py-3 text-right font-mono">{formatObservation(period.net_realized_pnl, (amount) => formatNumber(amount, 2))}</td></tr>)}</tbody></table></div>}
          </section>
        </div>
      )}
    </main>
  )
}

const Metric = ({ label, value }: { label: string; value: string }) => (
  <div className="rounded-xl border border-border-subtle bg-surface p-4">
    <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">{label}</p>
    <p className="mt-2 font-mono text-xl font-bold text-white">{value}</p>
  </div>
)

const AccountMetric = ({ label, value, currency }: { label: string; value: number; currency: string }) => <div><dt className="text-xs text-gray-600">{label}</dt><dd className="mt-1 font-mono font-semibold text-gray-200">{formatNumber(value, 2)} {currency}</dd></div>

const BreakdownTable = ({
  title,
  rows,
  keyField,
}: {
  title: string
  rows: LivePerformance['per_strategy']
  keyField: 'strategy_id' | 'instrument_id'
}) => (
  <div className="overflow-hidden rounded-xl border border-border-subtle bg-surface">
    <h2 className="border-b border-border-subtle px-4 py-3 font-bold">{title}</h2>
    <div className="overflow-x-auto">
      <table className="w-full text-left text-sm">
        <thead className="bg-surface-elevated text-xs uppercase text-gray-600"><tr><th className="px-4 py-2">Name</th><th className="px-4 py-2">Trades</th><th className="px-4 py-2 text-right">Net P&amp;L</th></tr></thead>
        <tbody>{rows.map((row) => <tr key={row[keyField] ?? 'unattributed'} className="border-t border-border-subtle"><td className="px-4 py-3 font-medium">{row[keyField] ?? 'Unattributed'}</td><td className="px-4 py-3 text-gray-400">{row.trade_count}</td><td className="px-4 py-3 text-right font-mono">{formatObservation(row.net_realized_pnl, (amount) => formatNumber(amount, 2))}</td></tr>)}</tbody>
      </table>
    </div>
  </div>
)
