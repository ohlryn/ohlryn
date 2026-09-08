import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import type { MonitorConnection, NewMonitorConnection } from '../types/connection'
import { clearMonitorAccessToken } from '../services/authSession'

export const normalizeConnection = (
  connection: NewMonitorConnection,
): NewMonitorConnection => {
  const name = connection.name.trim()
  if (!name) throw new Error('Connection name is required')

  let url: URL
  try {
    url = new URL(connection.baseUrl)
  } catch {
    throw new Error('Server base URL is invalid')
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('Server base URL must use HTTP or HTTPS')
  }
  url.pathname = url.pathname.replace(/\/+$/, '')
  url.search = ''
  url.hash = ''
  const baseUrl = url.toString().replace(/\/$/, '')

  return {
    name,
    baseUrl,
  }
}

const connectionId = (): string => {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`
}

const migratePersistedConnections = (persistedState: unknown): Partial<ConnectionStore> => {
  if (persistedState === null || typeof persistedState !== 'object') return {}
  const persisted = persistedState as Record<string, unknown>
  const values = Array.isArray(persisted.connections) ? persisted.connections : []
  const connections = values.flatMap((value): MonitorConnection[] => {
    if (value === null || typeof value !== 'object') return []
    const candidate = value as Record<string, unknown>
    if (
      typeof candidate.id !== 'string' ||
      typeof candidate.name !== 'string' ||
      typeof candidate.baseUrl !== 'string'
    ) {
      return []
    }
    try {
      return [{ id: candidate.id, ...normalizeConnection(candidate as NewMonitorConnection) }]
    } catch {
      return []
    }
  })
  const selectedConnectionId =
    typeof persisted.selectedConnectionId === 'string' &&
    connections.some(({ id }) => id === persisted.selectedConnectionId)
      ? persisted.selectedConnectionId
      : null
  return { connections, selectedConnectionId }
}

interface ConnectionStore {
  connections: MonitorConnection[]
  selectedConnectionId: string | null
  addConnection: (connection: NewMonitorConnection) => string
  updateConnection: (id: string, connection: NewMonitorConnection) => void
  removeConnection: (id: string) => void
  selectConnection: (id: string | null) => void
}

export const useConnectionStore = create<ConnectionStore>()(
  persist(
    (set) => ({
      connections: [],
      selectedConnectionId: null,
      addConnection: (connection) => {
        const id = connectionId()
        const normalized = normalizeConnection(connection)
        set((state) => ({
          connections: [...state.connections, { id, ...normalized }],
          selectedConnectionId: state.selectedConnectionId ?? id,
        }))
        return id
      },
      updateConnection: (id, connection) => {
        const normalized = normalizeConnection(connection)
        set((state) => ({
          connections: state.connections.map((item) =>
            item.id === id ? { id, ...normalized } : item,
          ),
        }))
      },
      removeConnection: (id) => {
        clearMonitorAccessToken(id)
        set((state) => ({
          connections: state.connections.filter((item) => item.id !== id),
          selectedConnectionId:
            state.selectedConnectionId === id ? null : state.selectedConnectionId,
        }))
      },
      selectConnection: (id) => set({ selectedConnectionId: id }),
    }),
    {
      name: 'ohlryn-monitor-connections',
      version: 2,
      migrate: (persistedState) => migratePersistedConnections(persistedState) as ConnectionStore,
      partialize: ({ connections, selectedConnectionId }) => ({
        connections,
        selectedConnectionId,
      }),
    },
  ),
)
