import { ArrowLeft, RefreshCw } from 'lucide-react'
import { useNavigate, useParams } from 'react-router-dom'
import { AvailabilityNotice } from '../components/AvailabilityNotice'
import { BotCard } from '../components/BotCard'
import { ConnectionStatusBadge } from '../components/ConnectionStatusBadge'
import { ManagedOrderTable } from '../components/ManagedOrderTable'
import { ReconciliationTable } from '../components/ReconciliationTable'
import { SafetyIncidentDetails } from '../components/SafetyIncidentDetails'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import { formatTimestamp } from '../utils/format'

export const ConnectionDetail = () => {
  const { connectionId } = useParams<{ connectionId: string }>()
  const navigate = useNavigate()
  const connection = useConnectionStore((state) =>
    state.connections.find((item) => item.id === connectionId),
  )
  const runtime = useObservationStore((state) =>
    connectionId ? state.states[connectionId] : undefined,
  )
  const reconnect = useObservationStore((state) => state.reconnect)

  if (!connection) return <main className="p-8 text-white">Connection not found.</main>
  const snapshot = runtime?.snapshot

  return (
    <main className="mx-auto max-w-7xl p-6 md:p-8">
      <button
        onClick={() => navigate('/')}
        className="mb-6 flex items-center gap-2 rounded-lg px-3 py-1.5 text-sm text-gray-500 hover:bg-surface-elevated hover:text-white"
      >
        <ArrowLeft className="h-4 w-4" /> Back to dashboard
      </button>

      <header className="mb-8 flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.18em] text-blue-400">Connection detail</p>
          <h1 className="mt-1 text-3xl font-bold tracking-tight text-white">{connection.name}</h1>
          <p className="mt-2 font-mono text-xs text-gray-500">
            {connection.baseUrl}{snapshot ? ` · ${snapshot.runtime_id}` : ''}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {runtime && <ConnectionStatusBadge status={runtime.status} />}
          <button
            aria-label={`Reconnect ${connection.name}`}
            onClick={() => reconnect(connection)}
            className="rounded-lg border border-border-subtle bg-surface-elevated p-2 text-gray-400 hover:text-white"
          >
            <RefreshCw className={`h-4 w-4 ${runtime?.status === 'connecting' ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </header>

      {!snapshot ? (
        <section className="rounded-xl border border-border-subtle bg-surface p-8 text-center text-sm text-gray-500">
          {runtime?.error ?? 'Waiting for the first public snapshot.'}
        </section>
      ) : (
        <div className="space-y-8">
          <section className="grid gap-4 lg:grid-cols-3">
            <div className={`rounded-xl border p-4 ${snapshot.safety.exposure_allowed ? 'border-emerald-500/20 bg-emerald-500/8' : 'border-red-500/30 bg-red-500/10'}`}>
              <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">Safety</p>
              <p className={`mt-2 font-bold ${snapshot.safety.exposure_allowed ? 'text-emerald-300' : 'text-red-300'}`}>
                {snapshot.safety.exposure_allowed ? 'Exposure allowed' : 'Exposure blocked'}
              </p>
              <p className="mt-1 text-sm text-gray-400">{snapshot.safety.state}</p>
              {snapshot.safety.reason && <p className="mt-2 text-xs text-red-200">{snapshot.safety.reason}</p>}
              <SafetyIncidentDetails safety={snapshot.safety} />
            </div>

            {snapshot.process.availability === 'available' && snapshot.process.value ? (
              <div className="rounded-xl border border-border-subtle bg-surface p-4">
                <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">Process</p>
                <p className="mt-2 font-bold capitalize text-white">{snapshot.process.value.status}</p>
                <p className="mt-1 text-sm text-gray-400">{snapshot.process.value.ticks} ticks · orders {snapshot.process.value.orders_enabled ? 'enabled' : 'disabled'}</p>
                <p className="mt-2 text-xs text-gray-600">Last tick {formatTimestamp(snapshot.process.value.last_tick_at)}</p>
              </div>
            ) : (
              <AvailabilityNotice label="Process" observation={snapshot.process} />
            )}

            {snapshot.evidence.availability === 'available' && snapshot.evidence.value ? (
              <div className="rounded-xl border border-border-subtle bg-surface p-4">
                <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">Evidence</p>
                <p className="mt-2 font-bold text-white">{snapshot.evidence.value.refused} refused · {snapshot.evidence.value.limit_breaches} limits</p>
                <p className="mt-1 text-sm text-gray-400">{snapshot.evidence.value.suppressed} suppressed · {snapshot.evidence.value.unmanaged_orders} unmanaged</p>
              </div>
            ) : (
              <AvailabilityNotice label="Evidence" observation={snapshot.evidence} />
            )}
          </section>

          <section>
            <div className="mb-3 flex items-baseline justify-between gap-3">
              <h2 className="text-lg font-bold text-white">Strategies</h2>
              <span className="text-xs text-gray-600">Captured {formatTimestamp(snapshot.captured_at)}</span>
            </div>
            {snapshot.strategies.availability === 'available' && snapshot.strategies.value ? (
              snapshot.strategies.value.length > 0 ? (
                <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
                  {snapshot.strategies.value.map((strategy) => (
                    <BotCard
                      key={strategy.strategy_id}
                      strategy={strategy}
                      onClick={() => navigate(`/bot/${connection.id}/${encodeURIComponent(strategy.strategy_id)}`)}
                    />
                  ))}
                </div>
              ) : (
                <div className="rounded-xl border border-border-subtle bg-surface-elevated p-8 text-center text-sm text-gray-500">No strategies recorded.</div>
              )
            ) : (
              <AvailabilityNotice label="Strategies" observation={snapshot.strategies} />
            )}
          </section>

          <section>
            <h2 className="mb-3 text-lg font-bold text-white">Managed orders</h2>
            {snapshot.orders.availability === 'available' && snapshot.orders.value ? (
              <ManagedOrderTable orders={snapshot.orders.value} />
            ) : (
              <AvailabilityNotice label="Orders" observation={snapshot.orders} />
            )}
          </section>

          <section>
            <h2 className="mb-3 text-lg font-bold text-white">Reconciliation</h2>
            {snapshot.evidence.value?.reconciliations.availability === 'available' && snapshot.evidence.value.reconciliations.value ? (
              <ReconciliationTable entries={snapshot.evidence.value.reconciliations.value} />
            ) : snapshot.evidence.value ? (
              <AvailabilityNotice label="Reconciliation" observation={snapshot.evidence.value.reconciliations} />
            ) : (
              <AvailabilityNotice label="Evidence" observation={snapshot.evidence} />
            )}
          </section>

          {snapshot.evidence.value?.costs && (
            <section>
              <h2 className="mb-3 text-lg font-bold text-white">Cost reconciliation</h2>
              {snapshot.evidence.value.costs.availability === 'available' &&
              snapshot.evidence.value.costs.value ? (
                <div className="rounded-xl border border-border-subtle bg-surface p-4">
                  <p className="font-semibold text-white">
                    {snapshot.evidence.value.costs.value.pending} pending ·{' '}
                    {snapshot.evidence.value.costs.value.failed} failed ·{' '}
                    {snapshot.evidence.value.costs.value.unavailable} unavailable
                  </p>
                  <p className="mt-1 text-sm text-gray-400">
                    {snapshot.evidence.value.costs.value.unmatched} unmatched ·{' '}
                    {snapshot.evidence.value.costs.value.orphan} orphan
                  </p>
                  <p className="mt-2 text-xs text-gray-600">
                    Last success{' '}
                    {formatTimestamp(snapshot.evidence.value.costs.value.last_success_at)}
                  </p>
                </div>
              ) : (
                <AvailabilityNotice
                  label="Cost reconciliation"
                  observation={snapshot.evidence.value.costs}
                />
              )}
            </section>
          )}

        </div>
      )}
    </main>
  )
}
