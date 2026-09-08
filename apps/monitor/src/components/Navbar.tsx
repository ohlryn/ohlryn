import { Activity, AlertTriangle, Bot, Check, ChevronDown, Code, Globe, LayoutDashboard, ScrollText, Settings } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { initialObservationState } from '../state/observationState'
import { useConnectionStore } from '../store/connectionStore'
import { useObservationStore } from '../store/observationStore'

export const Navbar = ({ onManageConnections }: { onManageConnections: () => void }) => {
  const navigate = useNavigate()
  const location = useLocation()
  const connections = useConnectionStore((state) => state.connections)
  const selectedConnectionId = useConnectionStore((state) => state.selectedConnectionId)
  const selectConnection = useConnectionStore((state) => state.selectConnection)
  const states = useObservationStore((state) => state.states)
  const [dropdownOpen, setDropdownOpen] = useState(false)
  const dropdownRef = useRef<HTMLDivElement>(null)
  const routeConnectionId = location.pathname.match(/^\/(?:bot|bots|performance|strategy|logs|universe)\/([^/]+)/)?.[1]
  const currentConnectionId = routeConnectionId ?? selectedConnectionId
  const currentConnection = connections.find((connection) => connection.id === currentConnectionId)

  useEffect(() => {
    if (routeConnectionId && routeConnectionId !== selectedConnectionId) {
      selectConnection(routeConnectionId)
    }
  }, [routeConnectionId, selectedConnectionId, selectConnection])

  useEffect(() => {
    const close = (event: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target as Node)) {
        setDropdownOpen(false)
      }
    }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [])

  const navigateToBots = (connectionId?: string | null) => {
    const targetId = connectionId ?? currentConnectionId ?? connections[0]?.id
    if (!targetId) {
      navigate('/')
      return
    }
    const firstStrategy = states[targetId]?.snapshot?.strategies.value?.[0]
    navigate(
      firstStrategy
        ? `/bot/${targetId}/${encodeURIComponent(firstStrategy.strategy_id)}`
        : `/bots/${targetId}`,
    )
  }

  const navLinkClass = (path: string) =>
    `flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm transition-all ${
      path === '/'
        ? location.pathname === '/'
          ? 'bg-blue-500/15 font-medium text-blue-400'
          : 'text-gray-500 hover:bg-surface-elevated hover:text-gray-200'
        : location.pathname.startsWith(path)
          ? 'bg-blue-500/15 font-medium text-blue-400'
          : 'text-gray-500 hover:bg-surface-elevated hover:text-gray-200'
    }`

  return (
    <nav className="z-50 flex h-12 shrink-0 items-center border-b border-border-subtle bg-surface px-5">
      <div className="flex items-center gap-1">
        <button
          onClick={() => navigate('/')}
          className="mr-4 text-[15px] font-bold tracking-tight text-white transition-colors hover:text-blue-400"
        >
          Bot Manager
        </button>
        <button onClick={() => navigate('/')} className={navLinkClass('/')}>
          <LayoutDashboard className="h-3.5 w-3.5" /> Dashboard
        </button>
        {connections.length > 0 && (
          <>
            <button onClick={() => navigateToBots()} className={navLinkClass('/bot')}>
              <Bot className="h-3.5 w-3.5" /> Bots
            </button>
            {currentConnectionId && (
              <>
                <button onClick={() => navigate(`/performance/${currentConnectionId}`)} className={navLinkClass('/performance')}>
                  <Activity className="h-3.5 w-3.5" /> Performance
                </button>
                <button onClick={() => navigate(`/strategy/${currentConnectionId}`)} className={navLinkClass('/strategy')}>
                  <Code className="h-3.5 w-3.5" /> Strategy
                </button>
                <button onClick={() => navigate(`/universe/${currentConnectionId}`)} className={navLinkClass('/universe')}>
                  <Globe className="h-3.5 w-3.5" /> Universe
                </button>
                <button onClick={() => navigate(`/logs/${currentConnectionId}`)} className={navLinkClass('/logs')}>
                  <ScrollText className="h-3.5 w-3.5" /> Logs
                </button>
              </>
            )}
          </>
        )}
      </div>

      <div className="ml-auto flex items-center gap-2">
        {connections.length > 0 && (
          <div ref={dropdownRef} className="relative">
            <button
              onClick={() => setDropdownOpen((open) => !open)}
              className="flex items-center gap-2 rounded-lg border border-border-subtle bg-surface-elevated px-3 py-1.5 text-sm transition-all hover:border-border-hover"
            >
              {currentConnection ? (
                <>
                  {states[currentConnection.id]?.status === 'disconnected' ||
                  states[currentConnection.id]?.status === 'incompatible' ? (
                    <AlertTriangle className="h-3 w-3 text-red-500" />
                  ) : (
                    <span
                      className={`h-2 w-2 rounded-full ${states[currentConnection.id]?.status === 'live' ? 'bg-green-500' : 'bg-amber-500'}`}
                    />
                  )}
                  <span className="max-w-40 truncate font-medium text-white">
                    {currentConnection.name}
                  </span>
                </>
              ) : (
                <span className="text-gray-400">Select Process</span>
              )}
              <ChevronDown
                className={`h-3.5 w-3.5 text-gray-500 transition-transform ${dropdownOpen ? 'rotate-180' : ''}`}
              />
            </button>

            {dropdownOpen && (
              <div className="absolute right-0 top-full z-50 mt-1.5 w-72 rounded-xl border border-border-subtle bg-surface-elevated py-1.5 shadow-xl">
                <div className="px-3.5 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-gray-600">
                  Processes
                </div>
                {connections.map((connection, index) => {
                  const selected = connection.id === currentConnectionId
                  const state = states[connection.id] ?? initialObservationState()
                  const strategyCount = state.snapshot?.strategies.value?.length
                  return (
                    <button
                      key={connection.id}
                      onClick={() => {
                        selectConnection(connection.id)
                        setDropdownOpen(false)
                        navigateToBots(connection.id)
                      }}
                      className={`flex w-full items-center gap-3 px-3.5 py-2.5 text-sm transition-colors ${
                        selected ? 'bg-blue-500/10' : 'hover:bg-surface-overlay'
                      } ${index > 0 ? 'border-t border-border-subtle/50' : ''}`}
                    >
                      <span
                        className={`h-2 w-2 shrink-0 rounded-full ${
                          state.status === 'live'
                            ? 'bg-green-500'
                            : state.status === 'disconnected' || state.status === 'incompatible'
                              ? 'bg-red-500'
                              : 'bg-amber-500'
                        }`}
                      />
                      <div className="min-w-0 flex-1 text-left">
                        <div className={`truncate font-medium ${selected ? 'text-blue-400' : 'text-gray-200'}`}>
                          {connection.name}
                        </div>
                        <div className="truncate text-[11px] text-gray-600">
                          {state.snapshot?.runtime_id ?? connection.baseUrl}
                          {strategyCount !== undefined ? ` · ${strategyCount} bots` : ''}
                        </div>
                      </div>
                      {selected && <Check className="h-4 w-4 shrink-0 text-blue-400" />}
                    </button>
                  )
                })}
              </div>
            )}
          </div>
        )}
        <button
          aria-label="Manage connections"
          onClick={onManageConnections}
          className="rounded-lg p-2 text-gray-500 transition-all hover:bg-surface-elevated hover:text-white"
        >
          <Settings className="h-4 w-4" />
        </button>
      </div>
    </nav>
  )
}
