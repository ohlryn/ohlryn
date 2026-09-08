import { AlertTriangle, ArrowLeft, ShieldAlert } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { ConnectionStatusBadge } from '../components/ConnectionStatusBadge'
import { ManagedOrderTable } from '../components/ManagedOrderTable'
import { PositionTable } from '../components/PositionTable'
import { ReconciliationTable } from '../components/ReconciliationTable'
import { SafetyIncidentDetails } from '../components/SafetyIncidentDetails'
import { StrategyList } from '../components/StrategyList'
import { TradeHistoryTable } from '../components/TradeHistoryTable'
import { TradingChart } from '../components/TradingChart'
import { fetchRuntimeMonitor } from '../services/observationApi'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import type { ObservationValue, RuntimeMonitorSnapshot } from '../types/observation'
import { formatNumber } from '../utils/format'

type DetailTab = 'positions' | 'orders' | 'history' | 'reconciliation'

export const BotDetail = () => {
  const { connectionId, pair } = useParams<{ connectionId: string; pair: string }>()
  const navigate = useNavigate()
  const [activeTab, setActiveTab] = useState<DetailTab>('positions')
  const [monitorResult, setMonitorResult] = useState<ObservationValue<RuntimeMonitorSnapshot> | null>(null)
  const [monitorError, setMonitorError] = useState<string | null>(null)
  const [selectedInstrumentId, setSelectedInstrumentId] = useState<string | null>(null)
  const connection = useConnectionStore((state) =>
    state.connections.find((item) => item.id === connectionId),
  )
  const runtime = useObservationStore((state) =>
    connectionId ? state.states[connectionId] : undefined,
  )
  const snapshot = runtime?.snapshot
  const strategy = snapshot?.strategies.value?.find((item) => item.strategy_id === pair)

  useEffect(() => {
    if (!connection) return
    const controller = new AbortController()
    void fetchRuntimeMonitor(connection, controller.signal)
      .then(setMonitorResult)
      .catch((caught: unknown) => {
        if (!controller.signal.aborted) {
          setMonitorError(caught instanceof Error ? caught.message : 'Market observation request failed')
        }
      })
    return () => controller.abort()
  }, [connection])

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>
  if (!snapshot) return <main className="p-8 text-white">No observation snapshot available.</main>
  if (!strategy) return <main className="p-8 text-white">Strategy not found or unavailable.</main>

  const managedOrders = snapshot.orders.value ?? []
  const reconciliations = snapshot.evidence.value?.reconciliations
  const monitor = monitorResult?.value
  const marketStrategy = monitor?.strategies.value?.find(
    (item) => item.strategy_id === strategy.strategy_id,
  )
  const account = monitor?.account.value
  const marketInstrument =
    marketStrategy?.instruments.find(
      (instrument) => instrument.instrument_id === selectedInstrumentId,
    ) ?? marketStrategy?.instruments[0]
  const tabs: Array<{ key: DetailTab; label: string; count?: number }> = [
    { key: 'positions', label: 'Open Positions', count: strategy.positions.length },
    {
      key: 'orders',
      label: 'Managed Orders',
      count: snapshot.orders.availability === 'available' ? managedOrders.length : undefined,
    },
    { key: 'history', label: 'Trade History', count: strategy.trades.length },
    {
      key: 'reconciliation',
      label: 'Reconciliation',
      count: reconciliations?.availability === 'available' ? reconciliations.value?.length : undefined,
    },
  ]

  return (
    <div className="flex h-full min-h-0 overflow-hidden bg-surface-base text-white">
      <StrategyList
        strategies={snapshot.strategies.value ?? []}
        selectedId={strategy.strategy_id}
        onSelect={(nextStrategyId) =>
          navigate(`/bot/${connection.id}/${encodeURIComponent(nextStrategyId)}`)
        }
      />

      <main className="min-w-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-7xl p-6 md:p-8">
          <button
            onClick={() => navigate(`/bots/${connection.id}`)}
            className="mb-5 flex items-center gap-2 rounded-lg px-3 py-1.5 text-sm text-gray-500 transition-colors hover:bg-surface-elevated hover:text-white"
          >
            <ArrowLeft className="h-4 w-4" /> Back to {connection.name}
          </button>

          <header className="mb-6 flex flex-wrap items-start justify-between gap-4">
            <div>
              <h1 className="text-3xl font-bold tracking-tight text-white">{strategy.strategy_id}</h1>
              <p className="mt-2 font-mono text-xs text-gray-500">
                {snapshot.runtime_id} · revision {snapshot.revision}
              </p>
            </div>
            <div className="flex items-center gap-3">
              {account && (
                <div className="text-right">
                  <p className="font-mono text-sm font-bold text-white">{formatNumber(account.total_equity, 2)} {account.currency}</p>
                  <p className={`text-xs ${account.unrealized_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>Unrealized {account.unrealized_pnl >= 0 ? '+' : ''}{formatNumber(account.unrealized_pnl, 2)}</p>
                </div>
              )}
              {runtime && <ConnectionStatusBadge status={runtime.status} />}
            </div>
          </header>

          {monitorError ? (
            <div className="mb-6 rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{monitorError}</div>
          ) : monitorResult && (monitorResult.availability !== 'available' || !monitor) ? (
            <div className="mb-6"><AvailabilityNotice label="Market observation" observation={monitorResult} /></div>
          ) : monitor && monitor.strategies.availability !== 'available' ? (
            <div className="mb-6"><AvailabilityNotice label="Market strategies" observation={monitor.strategies} /></div>
          ) : marketStrategy ? (
            <section className="mb-6 rounded-xl border border-border-subtle bg-surface p-5 shadow-card">
              <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <div><h2 className="font-bold">Market</h2><p className="mt-1 text-xs text-gray-600">{marketStrategy.primary_timeframe} closed candles · capital weight {formatNumber(marketStrategy.capital_weight * 100, 1)}%</p></div>
                {marketStrategy.instruments.length > 1 && <div className="flex flex-wrap gap-1">{marketStrategy.instruments.map((instrument) => <button key={instrument.instrument_id} onClick={() => setSelectedInstrumentId(instrument.instrument_id)} className={`rounded px-2 py-1 font-mono text-xs ${marketInstrument?.instrument_id === instrument.instrument_id ? 'bg-blue-500/15 text-blue-300' : 'bg-surface-elevated text-gray-500 hover:text-gray-200'}`}>{instrument.instrument_id}</button>)}</div>}
              </div>
              {marketInstrument ? <TradingChart instrument={marketInstrument} /> : <p className="py-16 text-center text-sm text-gray-500">Market artifact has no instruments.</p>}
            </section>
          ) : monitorResult ? (
            <div className="mb-6 rounded-xl border border-amber-500/20 bg-amber-500/5 p-5 text-sm text-amber-200">No market metadata was published for this strategy.</div>
          ) : (
            <div className="mb-6 rounded-xl border border-border-subtle bg-surface p-5 text-sm text-gray-500">Loading market observation…</div>
          )}

          <section
            className={`mb-6 rounded-xl border px-4 py-3 ${
              snapshot.safety.exposure_allowed
                ? 'border-emerald-500/20 bg-emerald-500/8'
                : 'border-red-500/30 bg-red-500/10'
            }`}
          >
            <div className="flex items-center gap-2">
              <ShieldAlert
                className={`h-4 w-4 ${snapshot.safety.exposure_allowed ? 'text-emerald-300' : 'text-red-300'}`}
              />
              <h2
                className={`text-sm font-bold ${snapshot.safety.exposure_allowed ? 'text-emerald-300' : 'text-red-300'}`}
              >
                {snapshot.safety.exposure_allowed ? 'Exposure allowed' : 'Exposure blocked'} ·{' '}
                {snapshot.safety.state}
              </h2>
            </div>
            {snapshot.safety.reason && (
              <p className="mt-2 flex items-start gap-2 text-xs text-red-200">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5" /> {snapshot.safety.reason}
              </p>
            )}
            <SafetyIncidentDetails safety={snapshot.safety} />
          </section>

          <section className="overflow-hidden rounded-xl border border-border-subtle bg-surface shadow-card">
            <div role="tablist" aria-label="Bot observation" className="flex overflow-x-auto border-b border-border-subtle bg-surface-elevated/50 px-2">
              {tabs.map((tab) => {
                const selected = activeTab === tab.key
                return (
                  <button
                    key={tab.key}
                    role="tab"
                    aria-selected={selected}
                    onClick={() => setActiveTab(tab.key)}
                    className={`flex items-center gap-2 border-b-2 px-4 py-3 text-sm font-medium transition-colors ${
                      selected
                        ? 'border-blue-500 text-blue-400'
                        : 'border-transparent text-gray-500 hover:text-gray-200'
                    }`}
                  >
                    {tab.label}
                    {tab.count !== undefined && (
                      <span className="rounded bg-surface-overlay px-1.5 py-0.5 font-mono text-[10px] text-gray-500">
                        {tab.count}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>

            <div role="tabpanel" className="min-h-72 p-5">
              {activeTab === 'positions' && <PositionTable positions={strategy.positions} />}
              {activeTab === 'orders' &&
                (snapshot.orders.availability === 'available' ? (
                  <ManagedOrderTable orders={managedOrders} />
                ) : (
                  <AvailabilityNotice label="Orders" observation={snapshot.orders} />
                ))}
              {activeTab === 'history' && <TradeHistoryTable trades={strategy.trades} />}
              {activeTab === 'reconciliation' &&
                (reconciliations?.availability === 'available' && reconciliations.value ? (
                  <ReconciliationTable entries={reconciliations.value} />
                ) : reconciliations ? (
                  <AvailabilityNotice label="Reconciliation" observation={reconciliations} />
                ) : (
                  <AvailabilityNotice label="Evidence" observation={snapshot.evidence} />
                ))}
            </div>
          </section>
        </div>
      </main>
    </div>
  )
}
