import { AlertTriangle, Bot, Plus, Radio, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { ConnectionStatusBadge } from '../components/ConnectionStatusBadge'
import { SafetyIncidentDetails } from '../components/SafetyIncidentDetails'
import { fetchRuntimeMonitor } from '../services/observationApi'
import { initialObservationState } from '../state/observationState'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import type { RuntimeMonitorSnapshot } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

export const Dashboard = ({ onManageConnections }: { onManageConnections: () => void }) => {
  const navigate = useNavigate()
  const connections = useConnectionStore((state) => state.connections)
  const states = useObservationStore((state) => state.states)
  const reconnect = useObservationStore((state) => state.reconnect)
  const [monitors, setMonitors] = useState<Record<string, RuntimeMonitorSnapshot>>({})

  useEffect(() => {
    const controller = new AbortController()
    const refresh = async () => {
      const results = await Promise.all(
        connections.map(async (connection) => {
          try {
            const result = await fetchRuntimeMonitor(connection, controller.signal)
            return result.value ? ([connection.id, result.value] as const) : null
          } catch {
            return null
          }
        }),
      )
      if (!controller.signal.aborted) {
        setMonitors(Object.fromEntries(results.filter((result) => result !== null)))
      }
    }
    void refresh()
    const timer = window.setInterval(() => void refresh(), 60_000)
    return () => {
      controller.abort()
      window.clearInterval(timer)
    }
  }, [connections])

  const reconnectAll = () => {
    connections.forEach((connection) => reconnect(connection))
  }

  return (
    <main className="mx-auto max-w-7xl p-8">
      <header className="mb-8 flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold tracking-tight text-white">Active Processes</h1>
          <p className="mt-2 text-sm text-gray-500">
            Read-only runtime observations from the Ohlryn v1 API.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={onManageConnections}
            className="flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-elevated px-3 py-1.5 text-sm text-gray-400 transition-all hover:bg-surface-overlay hover:text-white"
          >
            <Plus className="h-4 w-4" /> Add
          </button>
          <button
            aria-label="Reconnect all processes"
            onClick={reconnectAll}
            className="rounded-lg border border-border-subtle bg-surface-elevated p-2 transition-all hover:border-border-hover hover:bg-surface-overlay"
          >
            <RefreshCw className="h-5 w-5 text-gray-400" />
          </button>
        </div>
      </header>

      {connections.length > 0 ? (
        <div role="list" aria-label="Processes" className="flex flex-col gap-3">
          {connections.map((connection) => {
            const state = states[connection.id] ?? initialObservationState()
            const snapshot = state.snapshot
            const process = snapshot?.process
            const strategies = snapshot?.strategies
            const evidence = snapshot?.evidence
            const safety = snapshot?.safety
            const account = monitors[connection.id]?.account.value

            return (
              <article
                key={connection.id}
                role="listitem"
                aria-label={connection.name}
                className={`group rounded-xl border bg-surface px-5 py-3.5 shadow-card transition-all hover:border-blue-500/40 hover:shadow-card-hover ${
                  state.status === 'disconnected' || state.status === 'incompatible'
                    ? 'border-red-500/30'
                    : 'border-border-subtle'
                }`}
              >
                <div className="flex items-center gap-3">
                  <div className="shrink-0 rounded-lg bg-blue-500/10 p-2">
                    <Bot className="h-5 w-5 text-blue-400" />
                  </div>
                  <button
                    onClick={() => navigate(`/bots/${connection.id}`)}
                    className="min-w-0 text-left"
                  >
                    <h2 className="truncate text-sm font-bold text-white transition-colors group-hover:text-blue-400">
                      {connection.name}
                    </h2>
                    <p className="mt-1 truncate font-mono text-[11px] text-gray-600">
                      {connection.baseUrl}
                      {snapshot ? ` · ${snapshot.runtime_id}` : ''}
                    </p>
                  </button>

                  <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-3">
                    {safety && (
                      <span
                        className={`rounded-lg border px-2 py-0.5 text-xs font-semibold ${
                          safety.exposure_allowed
                            ? 'border-emerald-500/20 bg-emerald-500/10 text-emerald-400'
                            : 'border-red-500/20 bg-red-500/10 text-red-400'
                        }`}
                      >
                        {safety.exposure_allowed ? 'Exposure allowed' : 'Exposure blocked'}
                      </span>
                    )}
                    {process?.availability === 'available' && process.value ? (
                      <span className="text-xs text-gray-400">
                        {process.value.status} · {process.value.ticks} ticks
                      </span>
                    ) : process ? (
                      <AvailabilityNotice label="Process" observation={process} compact />
                    ) : null}
                    {account && (
                      <span className="font-mono text-xs text-gray-300">
                        {formatNumber(account.total_equity, 2)} {account.currency} ·{' '}
                        <span className={account.unrealized_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'}>
                          {account.unrealized_pnl >= 0 ? '+' : ''}{formatNumber(account.unrealized_pnl, 2)} unrealized
                        </span>
                      </span>
                    )}
                    {strategies?.availability === 'available' ? (
                      <span className="rounded-lg bg-surface-elevated px-2 py-0.5 font-mono text-xs font-bold text-white">
                        {strategies.value?.length ?? 0}
                      </span>
                    ) : strategies ? (
                      <AvailabilityNotice label="Strategies" observation={strategies} compact />
                    ) : null}
                    <ConnectionStatusBadge status={state.status} />
                  </div>
                </div>

                <div className="mt-2 flex items-center gap-3 pl-[3.25rem] text-[11px] text-gray-600">
                  <Radio className="h-3 w-3" />
                  <span>revision {snapshot?.revision ?? 'not received'}</span>
                  <span>captured {formatTimestamp(snapshot?.captured_at ?? null)}</span>
                  {evidence?.availability === 'available' && evidence.value ? (
                    <span className="ml-auto">
                      {evidence.value.refused} refused · {evidence.value.limit_breaches} limits ·{' '}
                      {evidence.value.unmanaged_orders} unmanaged
                    </span>
                  ) : evidence ? (
                    <span className="ml-auto">
                      <AvailabilityNotice label="Evidence" observation={evidence} compact />
                    </span>
                  ) : null}
                  <button
                    onClick={() => reconnect(connection)}
                    className="text-gray-500 transition-colors hover:text-blue-400"
                  >
                    Reconnect
                  </button>
                  <button
                    onClick={() => navigate(`/bots/${connection.id}`)}
                    className="text-gray-500 transition-colors hover:text-blue-400"
                  >
                    Bots
                  </button>
                  <button onClick={() => navigate(`/performance/${connection.id}`)} className="text-gray-500 transition-colors hover:text-blue-400">Performance</button>
                  <button onClick={() => navigate(`/logs/${connection.id}`)} className="text-gray-500 transition-colors hover:text-blue-400">Logs</button>
                </div>

                {state.error && state.status !== 'live' && (
                  <p className="mt-3 ml-[3.25rem] rounded-lg bg-red-500/10 px-3 py-2 text-xs text-red-300">
                    {state.error}
                  </p>
                )}

                {safety && !safety.exposure_allowed && (
                  <div className="mt-3 ml-[3.25rem] rounded-lg border border-red-500/20 bg-red-500/5 px-3 py-2">
                    {safety.reason && (
                      <p className="flex items-start gap-2 text-xs text-red-300">
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {safety.reason}
                      </p>
                    )}
                    <SafetyIncidentDetails safety={safety} />
                  </div>
                )}
              </article>
            )
          })}
        </div>
      ) : (
        <section className="mx-auto mt-16 max-w-md rounded-2xl border border-border-subtle bg-surface p-12 text-center shadow-card">
          <div className="mx-auto mb-5 flex h-16 w-16 items-center justify-center rounded-2xl bg-surface-elevated">
            <Bot className="h-8 w-8 text-gray-600" />
          </div>
          <h2 className="mb-2 text-lg font-bold text-gray-200">No Processes Configured</h2>
          <p className="mb-6 text-sm text-gray-500">
            Add each bot server URL. Monitor tokens stay in this browser session; exchange
            credentials are never accepted.
          </p>
          <button
            onClick={onManageConnections}
            className="rounded-xl bg-blue-600 px-5 py-2.5 font-bold text-white shadow-glow-sm transition-all hover:bg-blue-500 hover:shadow-glow"
          >
            Add Connection
          </button>
        </section>
      )}
    </main>
  )
}
