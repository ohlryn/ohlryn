import { AlertTriangle } from 'lucide-react'
import type { ObservationValue } from '../types/observation'
import { availabilityLabel } from '../utils/format'

export const AvailabilityNotice = ({
  label,
  observation,
  compact = false,
}: {
  label: string
  observation: ObservationValue<unknown>
  compact?: boolean
}) => (
  <div
    className={`flex items-start gap-2 border border-amber-500/20 bg-amber-500/10 text-amber-200 ${
      compact ? 'rounded px-2 py-0.5 text-xs' : 'rounded-lg p-3 text-sm'
    }`}
  >
    <AlertTriangle className={`${compact ? 'mt-px h-3 w-3' : 'mt-0.5 h-4 w-4'} shrink-0`} />
    <div>
      <span className="font-semibold">{label}</span>
      <span className={compact ? 'ml-1' : 'ml-2'}>{availabilityLabel(observation)}</span>
    </div>
  </div>
)
