import { useEffect, useMemo, useState, useRef, useCallback } from 'react';
import { useBotStore, type ConnectionStatus } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import { RefreshCw, Bot, AlertTriangle, Radio, Plus, Trash2, Loader2, AlertCircle, X, GripVertical } from 'lucide-react';
import { ExchangeLogo } from '../components/ExchangeLogo';
import { getBots, invalidateApiCache } from '../services/api';
import type { BotConnection } from '../store/connectionStore';
import { useNavigate } from 'react-router-dom';
import { DndContext, closestCenter, PointerSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { SortableContext, verticalListSortingStrategy, arrayMove, useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { getErrorCode, getErrorMessage, getHttpStatus } from '../utils/errors';
import { getExchangeBgClass } from '../utils/exchangeBrand';

// --- Add Connection Modal ---

interface AddModalProps {
    onClose: () => void;
}

export const AddConnectionModal = ({ onClose }: AddModalProps) => {
    const { addConnection } = useConnectionStore();
    const [form, setForm] = useState({ name: '', url: 'http://localhost:8000', username: '', password: '' });
    const [error, setError] = useState<string | null>(null);
    const [isValidating, setIsValidating] = useState(false);

    const submitting = useRef(false);
    const handleAdd = async () => {
        if (submitting.current) return;
        if (!form.name || !form.url) { setError('Name and URL are required.'); return; }
        setError(null);
        submitting.current = true;
        setIsValidating(true);
        const temp: BotConnection = { id: 'temp', ...form, username: form.username || undefined, password: form.password || undefined };
        try {
            await getBots(temp);
            addConnection({ name: form.name, url: form.url, username: form.username || undefined, password: form.password || undefined });
            onClose();
        } catch (err: unknown) {
            if (getHttpStatus(err) === 401) setError('Authentication failed.');
            else if (getErrorCode(err) === 'ERR_NETWORK') setError('Network error: Could not connect.');
            else setError(`Connection failed: ${getErrorMessage(err, 'Unknown error')}`);
        } finally {
            invalidateApiCache('temp');
            submitting.current = false;
            setIsValidating(false);
        }
    };

    return (
        <div role="dialog" aria-label="Add connection" className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4 animate-fade-in">
            <div className="bg-surface border border-border-subtle rounded-2xl shadow-card-hover w-full max-w-md animate-scale-in">
                <div className="flex justify-between items-center p-5 border-b border-border-subtle">
                    <h2 className="text-lg font-bold text-white">Add Connection</h2>
                    <button type="button" onClick={onClose} className="text-gray-500 hover:text-white p-1.5 rounded-lg hover:bg-surface-elevated transition-all">
                        <X className="w-5 h-5" />
                    </button>
                </div>
                <form aria-label="Add connection" onSubmit={event => { event.preventDefault(); void handleAdd(); }} onKeyDown={event => { if (event.key === 'Enter' && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault(); }}>
                <div className="p-5 space-y-3">
                    {error && (
                        <div className="bg-red-500/10 text-red-400 text-xs p-2.5 rounded-lg flex items-start gap-2 border border-red-500/20">
                            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                            <span>{error}</span>
                        </div>
                    )}
                    <div>
                        <label className="block text-xs text-gray-500 mb-1.5 font-medium">Name</label>
                        <input
                            aria-label="Name" type="text" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
                            className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                            placeholder="Bot Server 1" disabled={isValidating} autoFocus
                        />
                    </div>
                    <div>
                        <label className="block text-xs text-gray-500 mb-1.5 font-medium">URL</label>
                        <input
                            aria-label="URL" type="text" value={form.url} onChange={e => setForm(f => ({ ...f, url: e.target.value }))}
                            className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm font-mono focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                            placeholder="http://localhost:8000" disabled={isValidating}
                        />
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                        <div>
                            <label className="block text-xs text-gray-500 mb-1.5 font-medium">Username</label>
                            <input
                                aria-label="Username" type="text" value={form.username} onChange={e => setForm(f => ({ ...f, username: e.target.value }))}
                                className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                disabled={isValidating}
                            />
                        </div>
                        <div>
                            <label className="block text-xs text-gray-500 mb-1.5 font-medium">Password</label>
                            <input
                                aria-label="Password" type="password" value={form.password} onChange={e => setForm(f => ({ ...f, password: e.target.value }))}
                                className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                disabled={isValidating}
                            />
                        </div>
                    </div>
                </div>
                <div className="p-4 border-t border-border-subtle flex justify-end gap-2">
                    <button type="button" onClick={onClose} disabled={isValidating} className="px-4 py-2 text-sm text-gray-500 hover:text-white rounded-lg hover:bg-surface-overlay transition-all">
                        Cancel
                    </button>
                    <button type="submit" disabled={isValidating} className="px-4 py-2 text-sm bg-blue-600 hover:bg-blue-500 text-white rounded-lg flex items-center gap-2 transition-all shadow-glow-sm hover:shadow-glow">
                        {isValidating && <Loader2 className="w-3 h-3 animate-spin" />}
                        {isValidating ? 'Verifying...' : 'Save'}
                    </button>
                </div>
                </form>
            </div>
        </div>
    );
};

const formatUptime = (seconds: number): string => {
    const d = Math.floor(seconds / 86400);
    const h = Math.floor((seconds % 86400) / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
};

// --- Sortable Connection Card ---

interface ConnectionCardProps {
    conn: BotConnection;
    connBots: ReturnType<typeof useBotStore.getState>['bots'];
    connStatus: ConnectionStatus | undefined;
    streams: ReturnType<typeof useBotStore.getState>['streamStatuses'][string];
    summary: ReturnType<typeof useBotStore.getState>['accountSummaries'][string];
    onRemove: () => void;
    onRename: (name: string) => void;
    navigate: ReturnType<typeof useNavigate>;
}

const SortableConnectionCard = ({ conn, connBots, connStatus, streams, summary, onRemove, onRename, navigate }: ConnectionCardProps) => {
    const botCount = connBots.length;
    const isError = connStatus?.status === 'error';
    const isRunning = connBots.some(b => b.is_running);
    const balance = summary?.account_balance;
    const exchangeName = connBots[0]?.exchange || '';

    const [isEditing, setIsEditing] = useState(false);
    const [editValue, setEditValue] = useState('');
    const inputRef = useRef<HTMLInputElement>(null);

    const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: conn.id, disabled: isEditing });
    const style = { transform: CSS.Transform.toString(transform), transition };

    useEffect(() => {
        if (isEditing && inputRef.current) { inputRef.current.focus(); inputRef.current.select(); }
    }, [isEditing]);

    const commitEdit = () => {
        const trimmed = editValue.trim();
        if (trimmed && trimmed !== conn.name) onRename(trimmed);
        setIsEditing(false);
    };

    return (
        <div
            ref={setNodeRef}
            style={style}
            className={`group bg-surface border rounded-xl px-5 py-3.5 transition-all shadow-card hover:shadow-card-hover ${isDragging ? 'opacity-50 z-50' : ''} ${isError ? 'border-red-500/30 hover:border-red-500/50' : 'border-border-subtle hover:border-blue-500/40 hover:shadow-glow'}`}
        >
            {/* Row 1 */}
            <div className="flex items-center gap-3">
                {/* Drag handle */}
                <span
                    className="shrink-0 opacity-0 group-hover:opacity-60 hover:!opacity-100 cursor-grab active:cursor-grabbing transition-opacity"
                    {...attributes} {...listeners}
                >
                    <GripVertical className="w-3.5 h-3.5 text-gray-500" />
                </span>

                {/* Logo */}
                <div className={`p-2 rounded-lg shrink-0 ${isError ? 'bg-red-500/10' : exchangeName ? getExchangeBgClass(exchangeName) : 'bg-blue-500/10'}`}>
                    {exchangeName ? (
                        <ExchangeLogo exchange={exchangeName} className="w-5 h-5" />
                    ) : (
                        <Bot className={`w-5 h-5 ${isError ? 'text-red-400' : 'text-blue-400'}`} />
                    )}
                </div>

                {/* Name (double-click to rename) */}
                <div className="flex items-center gap-2 min-w-0 shrink-0">
                    {isEditing ? (
                        <input
                            ref={inputRef}
                            value={editValue}
                            onChange={e => setEditValue(e.target.value)}
                            onBlur={commitEdit}
                            onKeyDown={e => { if (e.key === 'Enter') commitEdit(); else if (e.key === 'Escape') setIsEditing(false); }}
                            className="bg-surface border border-blue-500/50 rounded px-2 py-0.5 text-sm font-bold text-white outline-none w-40"
                            onClick={e => e.stopPropagation()}
                        />
                    ) : (
                        <span
                            className="text-sm font-bold text-white cursor-text"
                            onDoubleClick={(e) => { e.stopPropagation(); setEditValue(conn.name); setIsEditing(true); }}
                            title="Double-click to rename"
                        >
                            {conn.name}
                        </span>
                    )}
                </div>

                {/* The operator's own holdings: only when there is something to see */}
                {!isError && summary?.manual && (summary.manual.positions > 0 || summary.manual.review > 0) && (
                    <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); navigate(`/manual/${conn.id}`); }}
                        className="flex items-center gap-1.5 shrink-0"
                        title="Open the manual trading screen"
                    >
                        {summary.manual.positions > 0 && (
                            <span className="text-[11px] font-medium px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-300 border border-violet-500/25">
                                Manual {summary.manual.positions}
                            </span>
                        )}
                        {summary.manual.review > 0 && (
                            <span className="text-[11px] font-medium px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-400 border border-amber-500/25 flex items-center gap-1">
                                <AlertTriangle className="w-3 h-3" />{summary.manual.review}
                            </span>
                        )}
                    </button>
                )}

                {/* Balance stats */}
                {balance && !isError && (
                    <div className="flex items-center gap-4 ml-auto text-xs font-mono shrink-0">
                        <span className="text-white font-medium">
                            {balance.wallet_balance.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} <span className="text-gray-500">{balance.currency ?? 'USDT'}</span>
                        </span>
                        <span className={`font-medium ${balance.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                            {balance.unrealized_pnl >= 0 ? '+' : ''}{balance.unrealized_pnl.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </span>
                        <span className="text-gray-400">{summary.open_position_count ?? '—'} <span className="text-gray-500">pos</span></span>
                    </div>
                )}

                {(!balance || isError) && <div className="flex-1" />}

                {/* Bot count */}
                {isError ? (
                    <span className="font-mono text-xs font-bold text-red-400 bg-red-500/10 px-2 py-0.5 rounded-lg shrink-0">Disconnected</span>
                ) : (
                    <span className="font-mono text-xs font-bold text-white bg-surface-elevated px-2 py-0.5 rounded-lg shrink-0">{botCount}</span>
                )}

                {/* Status indicator */}
                <div className="shrink-0">
                    {isError ? (
                        <AlertTriangle className="w-3.5 h-3.5 text-red-500" />
                    ) : (
                        <span className="relative flex h-2.5 w-2.5">
                            {isRunning && <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-30" />}
                            <span className={`relative inline-flex rounded-full h-2.5 w-2.5 ${isRunning ? 'bg-green-500' : 'bg-red-500'}`} />
                        </span>
                    )}
                </div>

                {/* Delete */}
                <button
                    onClick={(e) => { e.stopPropagation(); if (window.confirm(`Remove "${conn.name}"?`)) onRemove(); }}
                    className="shrink-0 opacity-0 group-hover:opacity-100 text-gray-600 hover:text-red-400 p-1 rounded-lg hover:bg-red-500/10 transition-all"
                    title="Remove connection"
                >
                    <Trash2 className="w-3.5 h-3.5" />
                </button>
            </div>

            {/* Row 2 */}
            <div className="flex items-center gap-3 mt-1.5 ml-[3.25rem]">
                <span className="text-xs text-gray-500 truncate shrink min-w-0">{conn.url}</span>
                {connStatus?.uptimeSeconds != null && !isError && (
                    <span className="text-[11px] text-gray-600 shrink-0">up {formatUptime(connStatus.uptimeSeconds)}</span>
                )}

                {streams && !isError && (
                    <div className="flex gap-1.5 shrink-0">
                        {streams.map(s => {
                            const unavailable = s.connection_state === 'unknown' || (s.availability !== undefined && s.availability !== 'available');
                            const stateColor = unavailable ? 'bg-gray-500/15 text-gray-400 border-gray-500/20' : s.connection_state === 'connected'
                                ? 'bg-green-500/15 text-green-400 border-green-500/20'
                                : s.connection_state === 'reconnecting'
                                ? 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20'
                                : 'bg-red-500/15 text-red-400 border-red-500/20';
                            const expectedCount = s.expected.length > 0 ? s.expected.length : s.registered.length;
                            const hasIssue =
                                s.failed.length > 0 ||
                                s.missing_expected.length > 0 ||
                                s.registered.length !== s.active.length;
                            return (
                                <div key={s.stream_type} className={`flex items-center gap-1 text-[11px] border rounded px-1.5 py-0.5 ${hasIssue && !unavailable ? 'bg-red-500/15 text-red-400 border-red-500/20' : stateColor}`}>
                                    <Radio className="w-2.5 h-2.5" />
                                    <span className="font-medium">{s.stream_type}</span>
                                    <span className="opacity-70">{unavailable ? 'Unavailable' : `${s.active.length}/${expectedCount}`}</span>
                                </div>
                            );
                        })}
                    </div>
                )}

                {isError ? (
                    <span className="text-[11px] text-red-400 truncate">{connStatus?.error}</span>
                ) : (
                    <div className="flex items-center gap-2 ml-auto shrink-0">
                        {[
                            { label: 'Bots', path: botCount > 0 ? `/bots/${conn.id}` : null },
                            { label: 'Universe', path: connBots.some(b => b.is_cross_sectional) ? `/universe/${conn.id}` : null },
                            { label: 'Performance', path: `/performance/${conn.id}` },
                            { label: 'Strategy', path: `/strategy/${conn.id}` },
                            { label: 'Logs', path: `/logs/${conn.id}` },
                        ].map(({ label, path }) => path && (
                            <button
                                key={label}
                                onClick={(e) => { e.stopPropagation(); navigate(path); }}
                                className="text-[11px] text-gray-500 hover:text-blue-400 transition-colors"
                            >
                                {label}
                            </button>
                        ))}
                    </div>
                )}
            </div>
        </div>
    );
};

// --- Dashboard ---

export const Dashboard = () => {
    const { bots, fetchBots, connectionStatuses, streamStatuses, accountSummaries, startPolling, stopPolling, isLoading, error } = useBotStore();
    const { connections, removeConnection, updateConnection } = useConnectionStore();
    const { connectionOrder, setConnectionOrder } = useBotPreferencesStore();
    const navigate = useNavigate();
    const [showAddModal, setShowAddModal] = useState(false);

    useEffect(() => {
        startPolling();
        return () => stopPolling();
    }, [startPolling, stopPolling]);

    const sortedConnections = useMemo(() => {
        if (connectionOrder.length === 0) return connections;
        const orderMap = new Map(connectionOrder.map((id, i) => [id, i]));
        return [...connections].sort((a, b) => {
            const idxA = orderMap.get(a.id) ?? Infinity;
            const idxB = orderMap.get(b.id) ?? Infinity;
            return idxA - idxB;
        });
    }, [connections, connectionOrder]);

    const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }));

    const handleDragEnd = useCallback((event: DragEndEvent) => {
        const { active, over } = event;
        if (!over || active.id === over.id) return;
        const oldIndex = sortedConnections.findIndex(c => c.id === active.id);
        const newIndex = sortedConnections.findIndex(c => c.id === over.id);
        if (oldIndex === -1 || newIndex === -1) return;
        const reordered = arrayMove(sortedConnections.map(c => c.id), oldIndex, newIndex);
        setConnectionOrder(reordered);
    }, [sortedConnections, setConnectionOrder]);

    return (
        <div className="p-8 max-w-7xl mx-auto">
            <div className="flex justify-between items-center mb-8">
                <h1 className="text-3xl font-bold text-white tracking-tight">Active Processes</h1>
                <div className="flex items-center gap-2">
                    <button
                        onClick={() => setShowAddModal(true)}
                        className="flex items-center gap-1.5 px-3 py-1.5 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg text-sm text-gray-400 hover:text-white transition-all"
                    >
                        <Plus className="w-4 h-4" /> Add
                    </button>
                    <button
                        onClick={() => fetchBots()}
                        className="p-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg transition-all hover:border-border-hover"
                    >
                        <RefreshCw className={`w-5 h-5 text-gray-400 ${isLoading ? 'animate-spin' : ''}`} />
                    </button>
                </div>
            </div>

            {error && (
                <div className="bg-red-500/10 border border-red-500/30 text-red-400 p-4 rounded-lg mb-8 text-sm animate-fade-in">
                    {error}
                </div>
            )}

            <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEnd}>
                <SortableContext items={sortedConnections.map(c => c.id)} strategy={verticalListSortingStrategy}>
                    <div className="flex flex-col gap-3">
                        {sortedConnections.map((conn) => (
                            <SortableConnectionCard
                                key={conn.id}
                                conn={conn}
                                connBots={bots.filter(b => b.connectionId === conn.id)}
                                connStatus={connectionStatuses[conn.id]}
                                streams={streamStatuses[conn.id]}
                                summary={accountSummaries[conn.id]}
                                onRemove={() => removeConnection(conn.id)}
                                onRename={(name) => updateConnection(conn.id, { name })}
                                navigate={navigate}
                            />
                        ))}
                    </div>
                </SortableContext>
            </DndContext>

            {connections.length === 0 && (
                <div className="text-center mt-16 animate-fade-in">
                    <div className="bg-surface border border-border-subtle rounded-2xl p-12 max-w-md mx-auto shadow-card">
                        <div className="bg-surface-elevated rounded-2xl w-16 h-16 flex items-center justify-center mx-auto mb-5">
                            <Bot className="w-8 h-8 text-gray-600" />
                        </div>
                        <p className="text-lg font-bold text-gray-200 mb-2">No Processes Configured</p>
                        <p className="mb-6 text-sm text-gray-500">Add a new connection to start monitoring your trading bots.</p>
                        <button
                            onClick={() => setShowAddModal(true)}
                            className="px-5 py-2.5 bg-blue-600 hover:bg-blue-500 rounded-xl text-white font-bold transition-all shadow-glow-sm hover:shadow-glow"
                        >
                            Add Connection
                        </button>
                    </div>
                </div>
            )}

            {showAddModal && <AddConnectionModal onClose={() => setShowAddModal(false)} />}
        </div>
    );
};
