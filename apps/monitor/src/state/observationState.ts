import type { DeltaMessage, Snapshot } from '../types/observation'

export type ConnectionStatus =
  | 'connecting'
  | 'live'
  | 'stale'
  | 'disconnected'
  | 'incompatible'

export interface ObservationState {
  status: ConnectionStatus
  snapshot: Snapshot | null
  lastReceivedAt: string | null
  error: string | null
  resyncRequired: boolean
}

export type ObservationEvent =
  | { type: 'connect' }
  | { type: 'snapshot'; snapshot: Snapshot; receivedAt: string }
  | { type: 'delta'; message: DeltaMessage; receivedAt: string }
  | { type: 'disconnect'; reason: string }
  | { type: 'stale'; reason: string }
  | { type: 'incompatible'; reason: string }

export const initialObservationState = (): ObservationState => ({
  status: 'disconnected',
  snapshot: null,
  lastReceivedAt: null,
  error: null,
  resyncRequired: false,
})

const applyDelta = (snapshot: Snapshot, message: DeltaMessage): Snapshot => ({
  ...snapshot,
  ...message.changes,
  revision: message.revision,
  captured_at: message.captured_at,
})

export const transitionObservationState = (
  state: ObservationState,
  event: ObservationEvent,
): ObservationState => {
  switch (event.type) {
    case 'connect':
      return {
        ...state,
        status: 'connecting',
        error: null,
        resyncRequired: false,
      }
    case 'snapshot':
      return {
        status: 'live',
        snapshot: event.snapshot,
        lastReceivedAt: event.receivedAt,
        error: null,
        resyncRequired: false,
      }
    case 'delta': {
      const hasGap =
        state.snapshot === null ||
        state.snapshot.runtime_id !== event.message.runtime_id ||
        state.snapshot.revision !== event.message.from_revision
      if (hasGap) {
        return {
          ...state,
          status: 'stale',
          error: `Revision gap: expected ${state.snapshot?.revision ?? 'a snapshot'}, received ${event.message.from_revision}`,
          resyncRequired: true,
        }
      }
      return {
        status: 'live',
        snapshot: applyDelta(state.snapshot!, event.message),
        lastReceivedAt: event.receivedAt,
        error: null,
        resyncRequired: false,
      }
    }
    case 'disconnect':
      return {
        ...state,
        status: 'disconnected',
        error: event.reason,
        resyncRequired: false,
      }
    case 'stale':
      return {
        ...state,
        status: 'stale',
        error: event.reason,
        resyncRequired: true,
      }
    case 'incompatible':
      return {
        ...state,
        status: 'incompatible',
        error: event.reason,
        resyncRequired: false,
      }
  }
}
