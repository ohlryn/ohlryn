import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { useConnectionStore } from '../store/connectionStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import type { BotConnection } from '../store/connectionStore';
import { X, Trash2, Plus, Server, AlertCircle, Loader2, GripVertical } from 'lucide-react';
import { getBots, invalidateApiCache } from '../services/api';
import { DndContext, closestCenter, PointerSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { SortableContext, verticalListSortingStrategy, arrayMove, useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { getErrorCode, getErrorMessage, getHttpStatus } from '../utils/errors';
import { rejectBadBotUrl } from '../utils/botUrl';

// --- Sortable Connection Item ---

interface SortableConnectionItemProps {
    conn: BotConnection;
    onRemove: () => void;
    onRename: (newName: string) => void;
}

const SortableConnectionItem = ({ conn, onRemove, onRename }: SortableConnectionItemProps) => {
    const [isEditing, setIsEditing] = useState(false);
    const [editValue, setEditValue] = useState('');
    const inputRef = useRef<HTMLInputElement>(null);

    const {
        attributes,
        listeners,
        setNodeRef,
        transform,
        transition,
        isDragging,
    } = useSortable({ id: conn.id, disabled: isEditing });

    const style = {
        transform: CSS.Transform.toString(transform),
        transition,
    };

    useEffect(() => {
        if (isEditing && inputRef.current) {
            inputRef.current.focus();
            inputRef.current.select();
        }
    }, [isEditing]);

    const handleDoubleClick = () => {
        setEditValue(conn.name);
        setIsEditing(true);
    };

    const commitEdit = () => {
        const trimmed = editValue.trim();
        if (trimmed && trimmed !== conn.name) {
            onRename(trimmed);
        }
        setIsEditing(false);
    };

    const handleKeyDown = (e: React.KeyboardEvent) => {
        if (e.key === 'Enter') commitEdit();
        else if (e.key === 'Escape') setIsEditing(false);
    };

    return (
        <div
            ref={setNodeRef}
            style={style}
            className={`group bg-surface-elevated p-3.5 rounded-xl flex items-center gap-2 border border-border-subtle hover:border-border-hover transition-colors ${isDragging ? 'opacity-50 z-50' : ''}`}
        >
            {/* Drag Handle */}
            <span
                className="opacity-0 group-hover:opacity-60 hover:!opacity-100 cursor-grab active:cursor-grabbing transition-opacity shrink-0"
                {...attributes}
                {...listeners}
            >
                <GripVertical className="w-4 h-4 text-gray-500" />
            </span>

            {/* Name + URL */}
            <div className="flex-1 min-w-0">
                {isEditing ? (
                    <input
                        ref={inputRef}
                        value={editValue}
                        onChange={(e) => setEditValue(e.target.value)}
                        onBlur={commitEdit}
                        onKeyDown={handleKeyDown}
                        className="w-full bg-surface border border-blue-500/50 rounded px-2 py-0.5 text-sm font-semibold text-white outline-none"
                    />
                ) : (
                    <h3
                        className="font-semibold text-white text-sm cursor-text truncate"
                        onDoubleClick={handleDoubleClick}
                        title="Double-click to rename"
                    >
                        {conn.name}
                    </h3>
                )}
                <p className="text-xs text-gray-500 font-mono mt-0.5 truncate">{conn.url}</p>
            </div>

            {/* Delete */}
            <button
                onClick={onRemove}
                className="text-gray-600 hover:text-red-400 p-2 rounded-lg hover:bg-red-500/10 transition-all shrink-0"
            >
                <Trash2 className="w-4 h-4" />
            </button>
        </div>
    );
};

// --- Connection Manager Modal ---

interface ConnectionManagerProps {
    onClose: () => void;
}

export const ConnectionManager = ({ onClose }: ConnectionManagerProps) => {
    const { connections, addConnection, removeConnection, updateConnection } = useConnectionStore();
    const { connectionOrder, setConnectionOrder } = useBotPreferencesStore();
    const [isAdding, setIsAdding] = useState(false);

    // Form State
    const [name, setName] = useState('');
    const [url, setUrl] = useState('http://localhost:8000');
    const [username, setUsername] = useState('');
    const [password, setPassword] = useState('');

    // Validation State
    const [isValidating, setIsValidating] = useState(false);
    const [error, setError] = useState<string | null>(null);

    const sensors = useSensors(
        useSensor(PointerSensor, { activationConstraint: { distance: 5 } })
    );

    const sortedConnections = useMemo(() => {
        if (connectionOrder.length === 0) return connections;

        const orderMap = new Map(connectionOrder.map((id, i) => [id, i]));
        return [...connections].sort((a, b) => {
            const idxA = orderMap.get(a.id) ?? Infinity;
            const idxB = orderMap.get(b.id) ?? Infinity;
            return idxA - idxB;
        });
    }, [connections, connectionOrder]);

    const handleDragEnd = useCallback((event: DragEndEvent) => {
        const { active, over } = event;
        if (!over || active.id === over.id) return;

        const oldIndex = sortedConnections.findIndex(c => c.id === active.id);
        const newIndex = sortedConnections.findIndex(c => c.id === over.id);
        if (oldIndex === -1 || newIndex === -1) return;

        const reordered = arrayMove(sortedConnections.map(c => c.id), oldIndex, newIndex);
        setConnectionOrder(reordered);
    }, [sortedConnections, setConnectionOrder]);

    const submitting = useRef(false);
    const handleAdd = async () => {
        if (submitting.current) return;
        if (!name || !url) {
            setError("Name and URL are required.");
            return;
        }

        const rejection = rejectBadBotUrl(url);
        if (rejection) {
            setError(rejection);
            return;
        }

        setError(null);
        submitting.current = true;
        setIsValidating(true);

        const tempConnection: BotConnection = {
            id: 'temp',
            name,
            url,
            username: username || undefined,
            password: password || undefined
        };

        try {
            await getBots(tempConnection);
            // If successful, add connection
            addConnection({
                name,
                url,
                username: username || undefined,
                password: password || undefined
            });
            setIsAdding(false);
            setName('');
            setUrl('http://localhost:8000');
            setUsername('');
            setPassword('');
        } catch (err: unknown) {
            console.error("Connection validation failed:", err);
            if (getHttpStatus(err) === 401) {
                setError("Authentication failed: Invalid username or password.");
            } else if (getErrorCode(err) === "ERR_NETWORK") {
                setError("Network error: Could not connect to server. Check URL and ensure server is running.");
            } else {
                setError(`Connection failed: ${getErrorMessage(err, "Unknown error")}`);
            }
        } finally {
            invalidateApiCache('temp');
            submitting.current = false;
            setIsValidating(false);
        }
    };

    return (
        <div role="dialog" aria-label="Manage connections" className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4 animate-fade-in">
            <div className="bg-surface border border-border-subtle rounded-2xl shadow-card-hover w-full max-w-md animate-scale-in">
                <div className="flex justify-between items-center p-5 border-b border-border-subtle">
                    <h2 className="text-lg font-bold text-white flex items-center gap-2">
                        <Server className="w-5 h-5 text-blue-400" /> Manage Connections
                    </h2>
                    <button onClick={onClose} className="text-gray-500 hover:text-white p-1.5 rounded-lg hover:bg-surface-elevated transition-all">
                        <X className="w-5 h-5" />
                    </button>
                </div>

                <div className="p-5 max-h-[60vh] overflow-y-auto">
                    {connections.length === 0 && !isAdding && (
                        <div className="text-center text-gray-600 py-8">
                            No connections added yet.
                        </div>
                    )}

                    <DndContext
                        sensors={sensors}
                        collisionDetection={closestCenter}
                        onDragEnd={handleDragEnd}
                    >
                        <SortableContext
                            items={sortedConnections.map(c => c.id)}
                            strategy={verticalListSortingStrategy}
                        >
                            <div className="space-y-2">
                                {sortedConnections.map(conn => (
                                    <SortableConnectionItem
                                        key={conn.id}
                                        conn={conn}
                                        onRemove={() => removeConnection(conn.id)}
                                        onRename={(newName) => updateConnection(conn.id, { name: newName })}
                                    />
                                ))}
                            </div>
                        </SortableContext>
                    </DndContext>

                    {isAdding && (
                        <form aria-label="Add connection" onSubmit={event => { event.preventDefault(); void handleAdd(); }} onKeyDown={event => { if (event.key === 'Enter' && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault(); }} className="mt-4 bg-surface-elevated p-4 rounded-xl border border-border-subtle space-y-3 animate-slide-up">
                            {error && (
                                <div className="bg-red-500/10 text-red-400 text-xs p-2.5 rounded-lg flex items-start gap-2 border border-red-500/20">
                                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                                    <span>{error}</span>
                                </div>
                            )}
                            <div>
                                <label className="block text-xs text-gray-500 mb-1.5 font-medium">Name</label>
                                <input
                                    type="text"
                                    aria-label="Name" value={name}
                                    onChange={e => setName(e.target.value)}
                                    className="w-full bg-surface border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                    placeholder="Bot Server 1"
                                    disabled={isValidating}
                                />
                            </div>
                            <div>
                                <label className="block text-xs text-gray-500 mb-1.5 font-medium">URL</label>
                                <input
                                    type="text"
                                    aria-label="URL" value={url}
                                    onChange={e => setUrl(e.target.value)}
                                    className="w-full bg-surface border border-border-subtle rounded-lg px-3 py-2 text-white text-sm font-mono focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                    placeholder="http://localhost:8000"
                                    disabled={isValidating}
                                />
                            </div>
                            <div className="grid grid-cols-2 gap-3">
                                <div>
                                    <label className="block text-xs text-gray-500 mb-1.5 font-medium">Username (Optional)</label>
                                    <input
                                        type="text"
                                        aria-label="Username" value={username}
                                        onChange={e => setUsername(e.target.value)}
                                        className="w-full bg-surface border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                        disabled={isValidating}
                                    />
                                </div>
                                <div>
                                    <label className="block text-xs text-gray-500 mb-1.5 font-medium">Password (Optional)</label>
                                    <input
                                        type="password"
                                        aria-label="Password" value={password}
                                        onChange={e => setPassword(e.target.value)}
                                        className="w-full bg-surface border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                        disabled={isValidating}
                                    />
                                </div>
                            </div>
                            <div className="flex justify-end gap-2 mt-3">
                                <button
                                    type="button"
                                    onClick={() => { setIsAdding(false); setError(null); }}
                                    className="px-4 py-2 text-sm text-gray-500 hover:text-white rounded-lg hover:bg-surface-overlay transition-all"
                                    disabled={isValidating}
                                >
                                    Cancel
                                </button>
                                <button
                                    type="submit"
                                    className="px-4 py-2 text-sm bg-blue-600 hover:bg-blue-500 text-white rounded-lg flex items-center gap-2 transition-all shadow-glow-sm hover:shadow-glow"
                                    disabled={isValidating}
                                >
                                    {isValidating && <Loader2 className="w-3 h-3 animate-spin" />}
                                    {isValidating ? 'Verifying...' : 'Save'}
                                </button>
                            </div>
                        </form>
                    )}
                </div>

                <div className="p-4 border-t border-border-subtle flex justify-end">
                    {!isAdding && (
                        <button
                            onClick={() => setIsAdding(true)}
                            className="flex items-center px-4 py-2.5 bg-blue-600 hover:bg-blue-500 text-white rounded-xl text-sm font-medium transition-all shadow-glow-sm hover:shadow-glow"
                        >
                            <Plus className="w-4 h-4 mr-2" /> Add Connection
                        </button>
                    )}
                </div>
            </div>
        </div>
    );
};
