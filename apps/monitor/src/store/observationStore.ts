import { create } from 'zustand'
import { ObservationSession } from '../services/observationSession'
import { initialObservationState, type ObservationState } from '../state/observationState'
import type { MonitorConnection } from '../types/connection'

const sessions = new Map<string, ObservationSession>()

interface ObservationStore {
  states: Record<string, ObservationState>
  syncConnections: (connections: MonitorConnection[]) => void
  reconnect: (connection: MonitorConnection) => void
  disconnect: (connectionId: string) => void
  setPreviewState: (connectionId: string, state: ObservationState) => void
}

const sameConnection = (left: MonitorConnection, right: MonitorConnection): boolean =>
  left.baseUrl === right.baseUrl

export const useObservationStore = create<ObservationStore>((set, get) => {
  const start = (connection: MonitorConnection) => {
    const existing = sessions.get(connection.id)
    if (existing && sameConnection(existing.connection, connection)) return
    existing?.stop()
    set((state) => ({
      states: { ...state.states, [connection.id]: initialObservationState() },
    }))
    const session = new ObservationSession(connection, {
      onState: (next) =>
        set((state) => ({ states: { ...state.states, [connection.id]: next } })),
    })
    sessions.set(connection.id, session)
    void session.start()
  }

  const disconnect = (connectionId: string) => {
    sessions.get(connectionId)?.stop()
    sessions.delete(connectionId)
  }

  return {
    states: {},
    syncConnections: (connections) => {
      const expected = new Set(connections.map((connection) => connection.id))
      for (const connectionId of sessions.keys()) {
        if (!expected.has(connectionId)) disconnect(connectionId)
      }
      set((state) => ({
        states: Object.fromEntries(
          Object.entries(state.states).filter(([connectionId]) => expected.has(connectionId)),
        ),
      }))
      for (const connection of connections) start(connection)
    },
    reconnect: (connection) => {
      disconnect(connection.id)
      start(connection)
    },
    disconnect,
    setPreviewState: (connectionId, state) =>
      set({ states: { ...get().states, [connectionId]: state } }),
  }
})
