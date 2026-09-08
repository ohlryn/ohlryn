import { ArrowLeft } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { fetchRuntimeMonitor } from '../services/observationApi'
import { useConnectionStore } from '../store/connectionStore'
import type { ObservationValue, RuntimeMonitorSnapshot } from '../types/observation'
import { formatNumber } from '../utils/format'

export const Strategy = () => {
  const { connectionId } = useParams<{ connectionId: string }>()
  const navigate = useNavigate()
  const connection = useConnectionStore((state) => state.connections.find((item) => item.id === connectionId))
  const [result, setResult] = useState<ObservationValue<RuntimeMonitorSnapshot> | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!connection) return
    const controller = new AbortController()
    void fetchRuntimeMonitor(connection, controller.signal).then(setResult).catch((caught: unknown) => {
      if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : 'Strategy metadata request failed')
    })
    return () => controller.abort()
  }, [connection])

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>
  const monitor = result?.value
  return <main className="mx-auto max-w-7xl p-6 md:p-8">
    <button onClick={() => navigate(`/bots/${connection.id}`)} className="mb-5 flex items-center gap-2 text-sm text-gray-500 hover:text-white"><ArrowLeft className="h-4 w-4" /> Back to {connection.name}</button>
    <header className="mb-7"><p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-400">Public runtime metadata</p><h1 className="mt-1 text-3xl font-bold">Strategies</h1><p className="mt-2 text-sm text-gray-500">Source code, parameters, and private configuration are not published.</p></header>
    {error ? <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{error}</div> : !result ? <div className="rounded-xl border border-border-subtle bg-surface p-8 text-center text-sm text-gray-500">Loading strategy metadata…</div> : result.availability !== 'available' || !monitor ? <AvailabilityNotice label="Market observation" observation={result} /> : monitor.strategies.availability !== 'available' || !monitor.strategies.value ? <AvailabilityNotice label="Strategy metadata" observation={monitor.strategies} /> : <div className="grid gap-4 md:grid-cols-2">{monitor.strategies.value.map((strategy) => <article key={strategy.strategy_id} className="rounded-xl border border-border-subtle bg-surface p-5"><h2 className="font-bold text-white">{strategy.strategy_id}</h2><dl className="mt-4 grid grid-cols-2 gap-4 text-sm"><div><dt className="text-xs text-gray-600">Primary timeframe</dt><dd className="mt-1 font-mono text-gray-200">{strategy.primary_timeframe}</dd></div><div><dt className="text-xs text-gray-600">Capital weight</dt><dd className="mt-1 font-mono text-gray-200">{formatNumber(strategy.capital_weight * 100, 1)}%</dd></div></dl><div className="mt-4 border-t border-border-subtle pt-4"><p className="text-xs text-gray-600">Instruments</p><div className="mt-2 flex flex-wrap gap-1">{strategy.instruments.map((instrument) => <span key={instrument.instrument_id} className="rounded bg-surface-elevated px-2 py-1 font-mono text-xs text-gray-300">{instrument.instrument_id}</span>)}</div></div></article>)}</div>}
  </main>
}
