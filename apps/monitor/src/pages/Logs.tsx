import { ArrowLeft, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { fetchDiagnostics } from '../services/observationApi'
import { useConnectionStore } from '../store/connectionStore'
import type { LiveDiagnostics, ObservationValue } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

export const Logs = () => {
  const { connectionId } = useParams<{ connectionId: string }>()
  const navigate = useNavigate()
  const connection = useConnectionStore((state) =>
    state.connections.find((item) => item.id === connectionId),
  )
  const [result, setResult] = useState<ObservationValue<LiveDiagnostics> | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [level, setLevel] = useState<'' | 'info' | 'warning' | 'critical'>('')

  const load = useCallback(async (signal?: AbortSignal, cursor?: string) => {
    if (!connection) return
    setLoading(true)
    setError(null)
    try {
      const next = await fetchDiagnostics(
        connection,
        200,
        signal,
        fetch,
        cursor,
        level || undefined,
      )
      setResult((current) =>
        cursor && current?.value && next.value
          ? { ...next, value: { ...next.value, events: [...current.value.events, ...next.value.events] } }
          : next,
      )
    } catch (caught) {
      if (!signal?.aborted) setError(caught instanceof Error ? caught.message : 'Diagnostics request failed')
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [connection, level])

  useEffect(() => {
    const controller = new AbortController()
    if (connection) {
      void fetchDiagnostics(connection, 200, controller.signal, fetch, undefined, level || undefined)
        .then((response) => setResult(response))
        .catch((caught: unknown) => {
          if (!controller.signal.aborted) {
            setError(caught instanceof Error ? caught.message : 'Diagnostics request failed')
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoading(false)
        })
    }
    return () => controller.abort()
  }, [connection, level])

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>

  return (
    <main className="mx-auto max-w-7xl p-6 md:p-8">
      <button onClick={() => navigate(`/bots/${connection.id}`)} className="mb-5 flex items-center gap-2 text-sm text-gray-500 hover:text-white"><ArrowLeft className="h-4 w-4" /> Back to {connection.name}</button>
      <header className="mb-7 flex items-start justify-between gap-4">
        <div><p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-400">Structured diagnostics</p><h1 className="mt-1 text-3xl font-bold">Logs</h1><p className="mt-2 text-sm text-gray-500">Latest public execution events · raw venue payloads are excluded</p><div className="mt-3 flex gap-1">{(['', 'info', 'warning', 'critical'] as const).map((value) => <button key={value || 'all'} onClick={() => setLevel(value)} className={`rounded px-2 py-1 text-xs capitalize ${level === value ? 'bg-blue-500/15 text-blue-300' : 'bg-surface-elevated text-gray-500'}`}>{value || 'all'}</button>)}</div></div>
        <button aria-label="Refresh diagnostics" onClick={() => void load()} className="rounded-lg border border-border-subtle bg-surface-elevated p-2 text-gray-400 hover:text-white"><RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} /></button>
      </header>
      {error ? <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-sm text-red-200">{error}</div> : !result ? <div className="rounded-xl border border-border-subtle bg-surface p-8 text-center text-sm text-gray-500">Loading diagnostics…</div> : result.availability !== 'available' || !result.value ? <AvailabilityNotice label="Diagnostics" observation={result} /> : (
        <section className="overflow-hidden rounded-xl border border-border-subtle bg-surface">
          <div className="border-b border-border-subtle px-4 py-3 text-xs text-gray-500">Showing {result.value.events.length} of {result.value.total_events} events</div>
          <div className="divide-y divide-border-subtle">
            {result.value.events.length === 0 ? <p className="p-8 text-center text-sm text-gray-500">No execution events recorded.</p> : result.value.events.map((event) => (
              <article key={`${event.event_id}:${event.occurred_at}`} className="grid gap-2 px-4 py-3 md:grid-cols-[11rem_8rem_1fr_auto] md:items-center">
                <time className="font-mono text-xs text-gray-600">{formatTimestamp(event.occurred_at)}</time>
                <span className={`w-fit rounded px-2 py-1 text-[10px] font-bold uppercase ${event.severity === 'critical' ? 'bg-red-500/15 text-red-300' : event.severity === 'warning' ? 'bg-amber-500/15 text-amber-300' : 'bg-blue-500/10 text-blue-300'}`}>{event.severity}</span>
                <div><p className="font-medium text-gray-200">{event.kind.replaceAll('_', ' ')}</p><p className="mt-1 text-xs text-gray-600">{event.instrument_id}{event.strategy_id ? ` · ${event.strategy_id}` : ''}{event.status ? ` · ${event.status}` : ''}</p></div>
                {(event.fill_quantity !== 0 || event.fill_price !== 0) && <span className="font-mono text-xs text-gray-500">{formatNumber(event.fill_quantity)} @ {formatNumber(event.fill_price, 2)}</span>}
              </article>
            ))}
          </div>
          {result.value.next_cursor && <div className="border-t border-border-subtle p-3 text-center"><button onClick={() => void load(undefined, result.value?.next_cursor ?? undefined)} className="rounded-lg bg-surface-elevated px-4 py-2 text-sm text-gray-300 hover:text-white">Load older events</button></div>}
        </section>
      )}
    </main>
  )
}
