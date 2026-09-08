import type { SafetyObservation } from '../types/observation'
import { formatTimestamp } from '../utils/format'

export const SafetyIncidentDetails = ({ safety }: { safety: SafetyObservation }) => {
  if (
    safety.incident_id === null &&
    safety.trigger === null &&
    safety.source === null &&
    safety.occurred_at === null
  ) {
    return null
  }
  return (
    <dl className="mt-3 grid gap-x-4 gap-y-1 border-t border-current/10 pt-3 text-xs sm:grid-cols-2">
      <div>
        <dt className="inline text-gray-500">Incident </dt>
        <dd className="inline font-mono text-gray-300">{safety.incident_id ?? 'Not recorded'}</dd>
      </div>
      <div>
        <dt className="inline text-gray-500">Occurred </dt>
        <dd className="inline text-gray-300">{formatTimestamp(safety.occurred_at)}</dd>
      </div>
      <div>
        <dt className="inline text-gray-500">Trigger </dt>
        <dd className="inline text-gray-300">{safety.trigger ?? 'Not recorded'}</dd>
      </div>
      <div>
        <dt className="inline text-gray-500">Source </dt>
        <dd className="inline text-gray-300">{safety.source ?? 'Not recorded'}</dd>
      </div>
    </dl>
  )
}
