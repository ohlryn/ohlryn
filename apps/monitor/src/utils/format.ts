import type { ObservationValue } from '../types/observation'

export const formatTimestamp = (value: string | null): string =>
  value ? new Date(value).toLocaleString() : 'Not recorded'

export const formatNumber = (value: number | null, digits = 4): string =>
  value === null ? '—' : new Intl.NumberFormat(undefined, { maximumFractionDigits: digits }).format(value)

export const formatObservation = <T>(
  observation: ObservationValue<T>,
  render: (value: T) => string,
): string => {
  if (observation.availability !== 'available' || observation.value === null) {
    return observation.reason ?? observation.availability
  }
  return render(observation.value)
}

export const availabilityLabel = (value: ObservationValue<unknown>): string =>
  value.availability === 'available'
    ? 'Available'
    : `${value.availability === 'unknown' ? 'Unknown' : 'Unavailable'} · ${value.reason ?? 'no reason'}`
