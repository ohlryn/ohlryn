import { Inbox } from 'lucide-react'
import type { Reconciliation } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

export const ReconciliationTable = ({ entries }: { entries: Reconciliation[] }) => {
  if (entries.length === 0) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-xl border border-border-subtle bg-surface-elevated p-8 text-sm text-gray-500">
        <Inbox className="h-4 w-4" /> No reconciliation exceptions
      </div>
    )
  }
  return (
    <div className="space-y-2">
      {entries.map((entry) => (
        <article key={entry.event_id} className="rounded-xl border border-amber-500/20 bg-amber-500/10 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong className="text-sm text-amber-200">{entry.kind} · {entry.instrument_id}</strong>
            <span className="text-xs uppercase text-amber-400">{entry.severity}</span>
          </div>
          <p className="mt-2 text-xs text-gray-400">
            Expected {entry.expected_direction ?? 'unknown'} {formatNumber(entry.expected_quantity)} · observed {entry.observed_direction ?? 'unknown'} {formatNumber(entry.observed_quantity)}
          </p>
          <p className="mt-1 text-xs text-gray-600">{formatTimestamp(entry.occurred_at)}</p>
        </article>
      ))}
    </div>
  )
}
