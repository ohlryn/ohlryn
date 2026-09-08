import type { ConnectionStatus } from '../state/observationState'

const classes: Record<ConnectionStatus, string> = {
  connecting: 'border-blue-500/30 bg-blue-500/10 text-blue-300',
  live: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300',
  stale: 'border-amber-500/30 bg-amber-500/10 text-amber-300',
  disconnected: 'border-red-500/30 bg-red-500/10 text-red-300',
  incompatible: 'border-fuchsia-500/30 bg-fuchsia-500/10 text-fuchsia-300',
}

export const ConnectionStatusBadge = ({ status }: { status: ConnectionStatus }) => (
  <span className={`rounded-full border px-2.5 py-1 text-xs font-semibold capitalize ${classes[status]}`}>
    {status}
  </span>
)
