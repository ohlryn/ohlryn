import { ArrowLeft } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { fetchRuntimeMonitor } from '../services/observationApi'
import { useConnectionStore } from '../store/connectionStore'
import type { ObservationValue, RuntimeMonitorSnapshot } from '../types/observation'

export const Universe = () => {
  const { connectionId } = useParams<{ connectionId: string }>()
  const navigate = useNavigate()
  const connection = useConnectionStore((state) => state.connections.find((item) => item.id === connectionId))
  const [result, setResult] = useState<ObservationValue<RuntimeMonitorSnapshot> | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!connection) return
    const controller = new AbortController()
    void fetchRuntimeMonitor(connection, controller.signal).then(setResult).catch((caught: unknown) => {
      if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : 'Universe request failed')
    })
    return () => controller.abort()
  }, [connection])

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>
  const monitor = result?.value
  const universes = monitor?.strategies.value?.filter((strategy) => strategy.universe_snapshot_identity !== null) ?? []
  return <main className="mx-auto max-w-7xl p-6 md:p-8">
    <button onClick={() => navigate(`/bots/${connection.id}`)} className="mb-5 flex items-center gap-2 text-sm text-gray-500 hover:text-white"><ArrowLeft className="h-4 w-4" /> Back to {connection.name}</button>
    <header className="mb-7"><p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-400">Published capability</p><h1 className="mt-1 text-3xl font-bold">Universe</h1><p className="mt-2 text-sm text-gray-500">Resolved dynamic selections only. Rebalance controls are intentionally absent.</p></header>
    {error ? <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{error}</div> : !result ? <div className="rounded-xl border border-border-subtle bg-surface p-8 text-center text-sm text-gray-500">Loading universe…</div> : result.availability !== 'available' || !monitor ? <AvailabilityNotice label="Market observation" observation={result} /> : monitor.strategies.availability !== 'available' || !monitor.strategies.value ? <AvailabilityNotice label="Universe metadata" observation={monitor.strategies} /> : universes.length === 0 ? <div className="rounded-xl border border-amber-500/20 bg-amber-500/5 p-6"><p className="font-semibold text-amber-200">Universe unavailable</p><p className="mt-2 text-sm text-gray-500">This runtime did not publish a dynamic-universe capability snapshot.</p></div> : <div className="space-y-4">{universes.map((strategy) => <article key={strategy.strategy_id} className="rounded-xl border border-border-subtle bg-surface p-5"><div className="flex flex-wrap items-baseline justify-between gap-3"><h2 className="font-bold">{strategy.strategy_id}</h2><span className="font-mono text-xs text-gray-600">snapshot {strategy.universe_snapshot_identity}</span></div><div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">{strategy.instruments.map((instrument) => <div key={instrument.instrument_id} className="rounded-lg bg-surface-elevated px-3 py-2 font-mono text-sm text-gray-300">{instrument.instrument_id}</div>)}</div></article>)}</div>}
  </main>
}
