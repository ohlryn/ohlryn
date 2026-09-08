import { useEffect, useState } from 'react'
import { BrowserRouter, Route, Routes } from 'react-router-dom'
import { ConnectionManager } from './components/ConnectionManager'
import { Navbar } from './components/Navbar'
import { BotDetail } from './pages/BotDetail'
import { ConnectionDetail } from './pages/ConnectionDetail'
import { Dashboard } from './pages/Dashboard'
import { Logs } from './pages/Logs'
import { Performance } from './pages/Performance'
import { Strategy } from './pages/Strategy'
import { Universe } from './pages/Universe'
import { useConnectionStore } from './store/connectionStore'
import { useObservationStore } from './store/observationStore'
import { exampleSnapshot } from './demo/exampleSnapshot'

const demoEnabled = (): boolean =>
  import.meta.env.DEV && new URLSearchParams(window.location.search).get('demo') === '1'

const RuntimeSessions = () => {
  const connections = useConnectionStore((state) => state.connections)
  const syncConnections = useObservationStore((state) => state.syncConnections)
  const setPreviewState = useObservationStore((state) => state.setPreviewState)

  useEffect(() => {
    if (demoEnabled()) {
      const demoConnection = {
        id: 'demo-canary',
        name: 'Demo canary',
        baseUrl: 'http://127.0.0.1:8000',
      }
      if (
        connections.length !== 1 ||
        connections[0]?.id !== demoConnection.id
      ) {
        useConnectionStore.setState({
          connections: [demoConnection],
          selectedConnectionId: demoConnection.id,
        })
      }
      setPreviewState(demoConnection.id, {
        status: 'live',
        snapshot: exampleSnapshot,
        lastReceivedAt: new Date().toISOString(),
        error: null,
        resyncRequired: false,
      })
      return
    }
    syncConnections(connections)
    return () => syncConnections([])
  }, [connections, setPreviewState, syncConnections])

  return null
}

const App = () => {
  const [showConnections, setShowConnections] = useState(false)
  return (
    <BrowserRouter>
      <div className="flex h-screen flex-col bg-surface-base text-white">
        <RuntimeSessions />
        <Navbar onManageConnections={() => setShowConnections(true)} />
        <div className="min-h-0 flex-1 overflow-auto">
          <Routes>
            <Route path="/" element={<Dashboard onManageConnections={() => setShowConnections(true)} />} />
            <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
            <Route path="/bot/:connectionId/:pair" element={<BotDetail />} />
            <Route path="/performance/:connectionId" element={<Performance />} />
            <Route path="/logs/:connectionId" element={<Logs />} />
            <Route path="/strategy/:connectionId" element={<Strategy />} />
            <Route path="/universe/:connectionId" element={<Universe />} />
          </Routes>
        </div>
        {showConnections && <ConnectionManager onClose={() => setShowConnections(false)} />}
      </div>
    </BrowserRouter>
  )
}

export default App
