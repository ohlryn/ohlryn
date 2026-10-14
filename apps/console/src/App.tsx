import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { Dashboard } from './pages/Dashboard';
import { BotDetail } from './pages/BotDetail';
import { ConnectionDetail } from './pages/ConnectionDetail';
import { Performance } from './pages/Performance';
import { Capital } from './pages/Capital';
import { Strategy } from './pages/Strategy';
import { Logs } from './pages/Logs';
import { Universe } from './pages/Universe';
import { Navbar } from './components/Navbar';
import { ManualTrading } from './manual/ManualTrading';

function App() {
  return (
    <BrowserRouter>
      <div className="h-screen flex flex-col bg-surface-base text-white">
        <Navbar />
        <div className="flex-1 overflow-auto">
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/performance/:connectionId" element={<Performance />} />
            <Route path="/capital/:connectionId" element={<Capital />} />
            <Route path="/strategy/:connectionId" element={<Strategy />} />
            <Route path="/logs/:connectionId" element={<Logs />} />
            <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
            <Route path="/bot/:connectionId/:pair" element={<BotDetail />} />
            <Route path="/manual/:connectionId" element={<ManualTrading />} />
            <Route path="/universe/:connectionId" element={<Universe />} />
          </Routes>
        </div>
      </div>
    </BrowserRouter>
  );
}

export default App;
