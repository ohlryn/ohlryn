import { useState, useRef, useEffect, useMemo } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { useBotStore } from '../store/botStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import { ChevronDown, Settings, LayoutDashboard, Bot, BarChart3, Code, ScrollText, Check, AlertTriangle, Globe, Wallet, HandCoins } from 'lucide-react';
import { ConnectionManager } from './ConnectionManager';
import { botDetailRoute } from '../utils/botRoute';

const formatUptime = (seconds: number): string => {
    const d = Math.floor(seconds / 86400);
    const h = Math.floor((seconds % 86400) / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
};

export const Navbar = () => {
    const navigate = useNavigate();
    const location = useLocation();
    const { connections } = useConnectionStore();
    const { bots, connectionStatuses, accountSummaries, fetchBots } = useBotStore();
    const { connectionOrder, lastConnectionId, setLastConnectionId } = useBotPreferencesStore();

    const sortedConnections = useMemo(() => {
        if (connectionOrder.length === 0) return connections;

        const orderMap = new Map(connectionOrder.map((id, i) => [id, i]));
        return [...connections].sort((a, b) => {
            const idxA = orderMap.get(a.id) ?? Infinity;
            const idxB = orderMap.get(b.id) ?? Infinity;
            return idxA - idxB;
        });
    }, [connections, connectionOrder]);

    const [dropdownOpen, setDropdownOpen] = useState(false);
    const [showConnectionManager, setShowConnectionManager] = useState(false);
    const dropdownRef = useRef<HTMLDivElement>(null);

    // Extract connectionId from URL, fall back to last selected
    const match = location.pathname.match(/\/(bot|bots|manual|performance|capital|strategy|logs|universe)\/([^/]+)/);
    const urlConnectionId = match?.[2];
    const currentConnectionId = urlConnectionId ?? lastConnectionId;
    const currentConnection = connections.find(c => c.id === currentConnectionId);
    const hasCrossSectional = bots.some(b => b.connectionId === currentConnectionId && b.is_cross_sectional);

    // Sync lastConnectionId when URL changes
    useEffect(() => {
        if (urlConnectionId && urlConnectionId !== lastConnectionId) {
            setLastConnectionId(urlConnectionId);
        }
    }, [urlConnectionId, lastConnectionId, setLastConnectionId]);

    // Fetch bots on-demand when dropdown opens
    const handleDropdownToggle = () => {
        const opening = !dropdownOpen;
        setDropdownOpen(opening);
        if (opening) fetchBots();
    };

    // Close dropdown on outside click
    useEffect(() => {
        const handler = (e: MouseEvent) => {
            if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
                setDropdownOpen(false);
            }
        };
        document.addEventListener('mousedown', handler);
        return () => document.removeEventListener('mousedown', handler);
    }, []);

    const handleSelectConnection = (connId: string) => {
        setDropdownOpen(false);
        const connBots = bots.filter(b => b.connectionId === connId);

        if (location.pathname.startsWith('/manual')) {
            navigate(`/manual/${connId}`);
        } else if (location.pathname.startsWith('/universe')) {
            navigate(`/universe/${connId}`);
        } else if (location.pathname.startsWith('/performance')) {
            navigate(`/performance/${connId}`);
        } else if (location.pathname.startsWith('/capital')) {
            navigate(`/capital/${connId}`);
        } else if (location.pathname.startsWith('/strategy')) {
            navigate(`/strategy/${connId}`);
        } else if (location.pathname.startsWith('/logs')) {
            navigate(`/logs/${connId}`);
        } else if (connBots.length > 0) {
            navigate(botDetailRoute(connBots[0]));
        } else {
            navigate(`/performance/${connId}`);
        }
    };

    const handleNavBots = () => {
        if (currentConnectionId) {
            const connBots = bots.filter(b => b.connectionId === currentConnectionId);
            if (connBots.length > 0) {
                navigate(botDetailRoute(connBots[0]));
                return;
            }
            navigate(`/bots/${currentConnectionId}`);
            return;
        }
        // Fallback: use first connection with bots
        for (const conn of connections) {
            const connBots = bots.filter(b => b.connectionId === conn.id);
            if (connBots.length > 0) {
                navigate(botDetailRoute(connBots[0]));
                return;
            }
        }
        navigate(connections.length > 0 ? `/bots/${connections[0].id}` : '/');
    };

    const handleNavManual = () => {
        const target = currentConnectionId ?? connections[0]?.id;
        navigate(target ? `/manual/${target}` : '/');
    };
    const manualReview = currentConnectionId ? accountSummaries[currentConnectionId]?.manual?.review ?? 0 : 0;

    const handleNavPerformance = () => {
        if (currentConnectionId) {
            navigate(`/performance/${currentConnectionId}`);
            return;
        }
        if (connections.length > 0) {
            navigate(`/performance/${connections[0].id}`);
            return;
        }
        navigate('/');
    };

    const handleNavCapital = () => {
        if (currentConnectionId) {
            navigate(`/capital/${currentConnectionId}`);
            return;
        }
        if (connections.length > 0) {
            navigate(`/capital/${connections[0].id}`);
            return;
        }
        navigate('/');
    };

    const handleNavStrategy = () => {
        if (currentConnectionId) {
            navigate(`/strategy/${currentConnectionId}`);
            return;
        }
        if (connections.length > 0) {
            navigate(`/strategy/${connections[0].id}`);
            return;
        }
        navigate('/');
    };

    const handleNavUniverse = () => {
        if (currentConnectionId) {
            navigate(`/universe/${currentConnectionId}`);
            return;
        }
        if (connections.length > 0) {
            navigate(`/universe/${connections[0].id}`);
            return;
        }
        navigate('/');
    };

    const handleNavLogs = () => {
        if (currentConnectionId) {
            navigate(`/logs/${currentConnectionId}`);
            return;
        }
        if (connections.length > 0) {
            navigate(`/logs/${connections[0].id}`);
            return;
        }
        navigate('/');
    };

    const isActive = (path: string) => {
        if (path === '/') return location.pathname === '/';
        return location.pathname.startsWith(path);
    };

    const navLinkClass = (path: string) =>
        `flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg transition-all ${
            isActive(path)
                ? 'bg-blue-500/15 text-blue-400 font-medium'
                : 'text-gray-500 hover:text-gray-200 hover:bg-surface-elevated'
        }`;

    return (
        <>
            <nav className="h-12 bg-surface border-b border-border-subtle flex items-center px-5 shrink-0 z-50">
                {/* Left: App title + Nav links */}
                <div className="flex items-center gap-1">
                    <button
                        onClick={() => navigate('/')}
                        className="font-bold text-white tracking-tight hover:text-blue-400 transition-colors text-[15px] mr-4"
                    >
                        Bot Manager
                    </button>

                    <button onClick={() => navigate('/')} className={navLinkClass('/')}>
                        <LayoutDashboard className="w-3.5 h-3.5" />
                        Dashboard
                    </button>
                    {connections.length > 0 && (
                        <>
                            <button onClick={handleNavBots} className={navLinkClass('/bot')}>
                                <Bot className="w-3.5 h-3.5" />
                                Bots
                            </button>
                            <button onClick={handleNavManual} className={navLinkClass('/manual')}>
                                <HandCoins className="w-3.5 h-3.5" />
                                Manual
                                {manualReview > 0 && <span className="w-1.5 h-1.5 rounded-full bg-amber-400" aria-label="needs review" />}
                            </button>
                            {hasCrossSectional && (
                                <button onClick={handleNavUniverse} className={navLinkClass('/universe')}>
                                    <Globe className="w-3.5 h-3.5" />
                                    Universe
                                </button>
                            )}
                            <button onClick={handleNavPerformance} className={navLinkClass('/performance')}>
                                <BarChart3 className="w-3.5 h-3.5" />
                                Performance
                            </button>
                            <button onClick={handleNavCapital} className={navLinkClass('/capital')}>
                                <Wallet className="w-3.5 h-3.5" />
                                Capital
                            </button>
                            <button onClick={handleNavStrategy} className={navLinkClass('/strategy')}>
                                <Code className="w-3.5 h-3.5" />
                                Strategy
                            </button>
                            <button onClick={handleNavLogs} className={navLinkClass('/logs')}>
                                <ScrollText className="w-3.5 h-3.5" />
                                Logs
                            </button>
                        </>
                    )}
                </div>

                {/* Right: Connection selector + Settings */}
                <div className="ml-auto flex items-center gap-2">
                    {connections.length > 0 && (
                        <div className="relative" ref={dropdownRef}>
                            <button
                                onClick={handleDropdownToggle}
                                className="flex items-center gap-2 px-3 py-1.5 bg-surface-elevated border border-border-subtle rounded-lg text-sm hover:border-border-hover transition-all"
                            >
                                {currentConnection ? (() => {
                                    const connErr = connectionStatuses[currentConnection.id]?.status === 'error';
                                    const connRunning = bots.some(b => b.connectionId === currentConnection.id && b.is_running);
                                    return <>
                                        {connErr
                                            ? <AlertTriangle className="w-3 h-3 text-red-500" />
                                            : <span className={`w-2 h-2 rounded-full ${connRunning ? 'bg-green-500' : 'bg-red-500'}`} />
                                        }
                                        <span className="text-white font-medium">{currentConnection.name}</span>
                                    </>;
                                })() : (
                                    <span className="text-gray-400">Select Process</span>
                                )}
                                <ChevronDown className={`w-3.5 h-3.5 text-gray-500 transition-transform ${dropdownOpen ? 'rotate-180' : ''}`} />
                            </button>

                            {dropdownOpen && (
                                <div className="absolute right-0 top-full mt-1.5 w-72 bg-surface-elevated border border-border-subtle rounded-xl shadow-xl z-50 py-1.5 animate-fade-in">
                                    <div className="px-3.5 py-1.5 text-[10px] font-semibold text-gray-600 uppercase tracking-wider">Processes</div>
                                    {sortedConnections.map((conn, idx) => {
                                        const isSelected = conn.id === currentConnectionId;
                                        const connStatus = connectionStatuses[conn.id];
                                        const isError = connStatus?.status === 'error';
                                        const connBots = bots.filter(b => b.connectionId === conn.id);
                                        const isRunning = connBots.some(b => b.is_running);
                                        return (
                                            <button
                                                key={conn.id}
                                                onClick={() => handleSelectConnection(conn.id)}
                                                className={`w-full flex items-center gap-3 px-3.5 py-2.5 text-sm transition-colors ${
                                                    isSelected ? 'bg-blue-500/10' : 'hover:bg-surface-overlay'
                                                } ${idx > 0 ? 'border-t border-border-subtle/50' : ''}`}
                                            >
                                                {isError
                                                    ? <AlertTriangle className="w-3 h-3 text-red-500 shrink-0" />
                                                    : <span className={`w-2 h-2 rounded-full shrink-0 ${isRunning ? 'bg-green-500' : 'bg-red-500'}`} />
                                                }
                                                <div className="flex-1 min-w-0 text-left">
                                                    <div className={`truncate font-medium ${isSelected ? 'text-blue-400' : 'text-gray-200'}`}>{conn.name}</div>
                                                    <div className="text-[11px] text-gray-600 truncate">{conn.url}{connBots.length > 0 ? ` · ${connBots.length} bots` : ''}{connStatus?.uptimeSeconds != null && !isError ? ` · up ${formatUptime(connStatus.uptimeSeconds)}` : ''}</div>
                                                </div>
                                                {isSelected && <Check className="w-4 h-4 text-blue-400 shrink-0" />}
                                            </button>
                                        );
                                    })}
                                </div>
                            )}
                        </div>
                    )}
                    <button
                        onClick={() => setShowConnectionManager(true)}
                        className="p-2 text-gray-500 hover:text-white hover:bg-surface-elevated rounded-lg transition-all"
                        title="Manage Connections"
                    >
                        <Settings className="w-4 h-4" />
                    </button>
                </div>
            </nav>

            {showConnectionManager && (
                <ConnectionManager onClose={() => setShowConnectionManager(false)} />
            )}
        </>
    );
};
