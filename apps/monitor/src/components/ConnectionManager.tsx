import { useState } from 'react'
import { AlertCircle, CheckCircle2, Loader2, Pencil, Plus, Server, Trash2, X } from 'lucide-react'
import { fetchSnapshot } from '../services/observationApi'
import {
  getMonitorAccessToken,
  setMonitorAccessToken,
} from '../services/authSession'
import { normalizeConnection, useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'
import type { MonitorConnection, NewMonitorConnection } from '../types/connection'

interface ConnectionManagerProps {
  onClose: () => void
}

const emptyForm = (): NewMonitorConnection => ({
  name: '',
  baseUrl: window.location.origin,
})

export const ConnectionManager = ({ onClose }: ConnectionManagerProps) => {
  const { connections, addConnection, updateConnection, removeConnection } =
    useConnectionStore()
  const [form, setForm] = useState<NewMonitorConnection | null>(null)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [accessToken, setAccessToken] = useState('')
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState<string | null>(null)

  const beginEdit = (connection: MonitorConnection) => {
    setEditingId(connection.id)
    setForm({
      name: connection.name,
      baseUrl: connection.baseUrl,
    })
    setAccessToken(getMonitorAccessToken(connection.id) ?? '')
    setError(null)
    setSuccess(null)
  }

  const cancelForm = () => {
    setForm(null)
    setEditingId(null)
    setAccessToken('')
    setError(null)
  }

  const submit = async () => {
    if (form === null) return
    setChecking(true)
    setError(null)
    setSuccess(null)
    try {
      const normalized = normalizeConnection(form)
      await fetchSnapshot(
        { id: editingId ?? 'connection-check', ...normalized },
        undefined,
        fetch,
        accessToken,
      )
      if (editingId === null) {
        const id = addConnection(normalized)
        setMonitorAccessToken(id, accessToken)
      } else {
        setMonitorAccessToken(editingId, accessToken)
        updateConnection(editingId, normalized)
        useObservationStore.getState().reconnect({ id: editingId, ...normalized })
      }
      setForm(null)
      setEditingId(null)
      setAccessToken('')
      setSuccess('Connection verified and saved.')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Connection validation failed')
    } finally {
      setChecking(false)
    }
  }

  const update = (field: keyof NewMonitorConnection, value: string) => {
    setForm((current) => (current === null ? current : { ...current, [field]: value }))
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm">
      <section
        aria-label="Manage connections"
        className="w-full max-w-lg rounded-2xl border border-border-subtle bg-surface shadow-card-hover"
      >
        <header className="flex items-center justify-between border-b border-border-subtle p-5">
          <h2 className="flex items-center gap-2 text-lg font-bold text-white">
            <Server className="h-5 w-5 text-blue-400" /> Manage connections
          </h2>
          <button
            aria-label="Close connection manager"
            onClick={onClose}
            className="rounded-lg p-1.5 text-gray-500 transition hover:bg-surface-elevated hover:text-white"
          >
            <X className="h-5 w-5" />
          </button>
        </header>

        <div className="max-h-[70vh] space-y-4 overflow-y-auto p-5">
          {success && (
            <div className="flex items-center gap-2 rounded-lg border border-emerald-500/20 bg-emerald-500/10 p-3 text-sm text-emerald-300">
              <CheckCircle2 className="h-4 w-4" /> {success}
            </div>
          )}
          {connections.length === 0 && form === null && (
            <p className="py-7 text-center text-sm text-gray-500">No connections added yet.</p>
          )}
          <div className="space-y-2">
            {connections.map((connection) => (
              <article
                key={connection.id}
                className="flex items-center gap-3 rounded-xl border border-border-subtle bg-surface-elevated p-3.5"
              >
                <div className="min-w-0 flex-1">
                  <h3 className="truncate text-sm font-semibold text-white">{connection.name}</h3>
                  <p className="truncate font-mono text-xs text-gray-500">{connection.baseUrl}</p>
                </div>
                <button
                  aria-label={`Edit ${connection.name}`}
                  onClick={() => beginEdit(connection)}
                  className="rounded-lg p-2 text-gray-500 hover:bg-blue-500/10 hover:text-blue-300"
                >
                  <Pencil className="h-4 w-4" />
                </button>
                <button
                  aria-label={`Delete ${connection.name}`}
                  onClick={() => removeConnection(connection.id)}
                  className="rounded-lg p-2 text-gray-500 hover:bg-red-500/10 hover:text-red-300"
                >
                  <Trash2 className="h-4 w-4" />
                </button>
              </article>
            ))}
          </div>

          {form && (
            <div className="space-y-3 rounded-xl border border-border-subtle bg-surface-elevated p-4">
              {error && (
                <div className="flex items-start gap-2 rounded-lg border border-red-500/20 bg-red-500/10 p-2.5 text-xs text-red-300">
                  <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" /> {error}
                </div>
              )}
              <label className="block text-xs font-medium text-gray-400">
                Connection name
                <input
                  value={form.name}
                  onChange={(event) => update('name', event.target.value)}
                  disabled={checking}
                  className="mt-1.5 w-full rounded-lg border border-border-subtle bg-surface px-3 py-2 text-sm text-white outline-none focus:border-blue-500/50"
                />
              </label>
              <label className="block text-xs font-medium text-gray-400">
                Server base URL
                <input
                  value={form.baseUrl}
                  onChange={(event) => update('baseUrl', event.target.value)}
                  disabled={checking}
                  className="mt-1.5 w-full rounded-lg border border-border-subtle bg-surface px-3 py-2 font-mono text-sm text-white outline-none focus:border-blue-500/50"
                />
              </label>
              <label className="block text-xs font-medium text-gray-400">
                Monitor access token
                <input
                  type="password"
                  autoComplete="current-password"
                  value={accessToken}
                  onChange={(event) => setAccessToken(event.target.value)}
                  disabled={checking}
                  className="mt-1.5 w-full rounded-lg border border-border-subtle bg-surface px-3 py-2 font-mono text-sm text-white outline-none focus:border-blue-500/50"
                />
              </label>
              <p className="text-xs text-gray-600">
                The monitor token stays in this browser session, survives refresh, and is removed
                when the tab or browser session ends. Exchange credentials are never accepted.
              </p>
              <div className="flex justify-end gap-2 pt-2">
                <button
                  onClick={cancelForm}
                  disabled={checking}
                  className="rounded-lg px-4 py-2 text-sm text-gray-400 hover:bg-surface-overlay hover:text-white"
                >
                  Cancel
                </button>
                <button
                  onClick={() => void submit()}
                  disabled={checking}
                  className="flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-500 disabled:opacity-60"
                >
                  {checking && <Loader2 className="h-4 w-4 animate-spin" />}
                  Verify &amp; save
                </button>
              </div>
            </div>
          )}
        </div>

        {form === null && (
          <footer className="flex justify-end border-t border-border-subtle p-4">
            <button
              onClick={() => {
                setForm(emptyForm())
                setEditingId(null)
                setAccessToken('')
                setSuccess(null)
              }}
              className="flex items-center gap-2 rounded-xl bg-blue-600 px-4 py-2.5 text-sm font-medium text-white shadow-glow-sm hover:bg-blue-500"
            >
              <Plus className="h-4 w-4" /> Add connection
            </button>
          </footer>
        )}
      </section>
    </div>
  )
}
