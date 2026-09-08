import {
  initialObservationState,
  transitionObservationState,
} from './observationState'
import type { DeltaMessage, Snapshot } from '../types/observation'

const snapshot: Snapshot = {
  api_version: 'v1',
  runtime_id: 'canary',
  revision: 'run:2',
  captured_at: '2026-08-27T05:30:00Z',
  safety: {
    artifact_status: 'available',
    schema_version: 1,
    revision: 1,
    state: 'running',
    incident_id: null,
    occurred_at: null,
    trigger: null,
    source: null,
    reason: null,
    exposure_allowed: true,
  },
  process: {
    availability: 'available',
    reason: null,
    value: {
      status: 'running',
      started_at: '2026-08-27T05:29:00Z',
      last_tick_at: '2026-08-27T05:30:00Z',
      stopped_at: null,
      orders_enabled: false,
      tick_interval_seconds: 5,
      ticks: 2,
    },
  },
  orders: { availability: 'available', reason: null, value: [] },
  strategies: { availability: 'available', reason: null, value: [] },
  evidence: {
    availability: 'unknown',
    reason: 'artifact-not-recorded',
    value: null,
  },
}

const delta = (fromRevision: string, revision: string): DeltaMessage => ({
  type: 'delta',
  api_version: 'v1',
  runtime_id: 'canary',
  from_revision: fromRevision,
  revision,
  captured_at: '2026-08-27T05:30:05Z',
  changes: {
    process: {
      availability: 'available',
      reason: null,
      value: {
        ...snapshot.process.value!,
        last_tick_at: '2026-08-27T05:30:05Z',
        ticks: 3,
      },
    },
  },
})

describe('observation transport state', () => {
  it('converges from a REST snapshot through a sequential WebSocket delta', () => {
    const connecting = transitionObservationState(initialObservationState(), {
      type: 'connect',
    })
    const bootstrapped = transitionObservationState(connecting, {
      type: 'snapshot',
      snapshot,
      receivedAt: '2026-08-27T05:30:01Z',
    })
    const updated = transitionObservationState(bootstrapped, {
      type: 'delta',
      message: delta('run:2', 'run:3'),
      receivedAt: '2026-08-27T05:30:06Z',
    })

    expect(updated.status).toBe('live')
    expect(updated.snapshot?.revision).toBe('run:3')
    expect(updated.snapshot?.process.value?.ticks).toBe(3)
    expect(updated.lastReceivedAt).toBe('2026-08-27T05:30:06Z')
    expect(updated.resyncRequired).toBe(false)
  })

  it('keeps the last good snapshot visibly stale when a revision gap appears', () => {
    const current = transitionObservationState(initialObservationState(), {
      type: 'snapshot',
      snapshot,
      receivedAt: '2026-08-27T05:30:01Z',
    })

    const gapped = transitionObservationState(current, {
      type: 'delta',
      message: delta('run:99', 'run:100'),
      receivedAt: '2026-08-27T05:31:00Z',
    })

    expect(gapped.status).toBe('stale')
    expect(gapped.snapshot).toBe(snapshot)
    expect(gapped.resyncRequired).toBe(true)
    expect(gapped.error).toMatch(/revision gap/i)
  })

  it('replaces stale state with a complete resync snapshot', () => {
    const stale = {
      ...initialObservationState(),
      status: 'stale' as const,
      snapshot,
      resyncRequired: true,
      error: 'revision gap',
    }
    const resynced = transitionObservationState(stale, {
      type: 'snapshot',
      snapshot: { ...snapshot, revision: 'run:100' },
      receivedAt: '2026-08-27T05:31:01Z',
    })

    expect(resynced.status).toBe('live')
    expect(resynced.snapshot?.revision).toBe('run:100')
    expect(resynced.resyncRequired).toBe(false)
    expect(resynced.error).toBeNull()
  })

  it('preserves the last good snapshot while disconnected', () => {
    const live = transitionObservationState(initialObservationState(), {
      type: 'snapshot',
      snapshot,
      receivedAt: '2026-08-27T05:30:01Z',
    })
    const disconnected = transitionObservationState(live, {
      type: 'disconnect',
      reason: 'socket closed',
    })

    expect(disconnected.status).toBe('disconnected')
    expect(disconnected.snapshot).toBe(snapshot)
    expect(disconnected.error).toBe('socket closed')
  })

  it('keeps version mismatch distinct from a normal disconnect', () => {
    const incompatible = transitionObservationState(initialObservationState(), {
      type: 'incompatible',
      reason: 'expected api_version v1, received v2',
    })

    expect(incompatible.status).toBe('incompatible')
    expect(incompatible.error).toMatch(/v2/)
  })
})
