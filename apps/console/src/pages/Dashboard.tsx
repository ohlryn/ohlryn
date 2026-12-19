import { useEffect, useMemo, useState, useRef } from 'react';
import { useBotStore } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import { Loader2, X } from 'lucide-react';
import { getBots, invalidateApiCache } from '../services/api';
import type { BotConnection } from '../store/connectionStore';
import { useNavigate } from 'react-router-dom';
import { getErrorCode, getErrorMessage, getHttpStatus } from '../utils/errors';
import { ActionButton } from '../components/ui/ActionButton';
import { Card } from '../components/ui/Card';
import { ErrorNotice } from '../components/ui/ErrorNotice';
import { TextInput } from '../components/ui/TextInput';
import { DashboardView } from './DashboardView';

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
            <Card variant="dialog" className="w-full max-w-md animate-scale-in">
                <div className="flex justify-between items-center p-5 border-b border-border-subtle">
                    <h2 className="text-lg font-bold text-white">Add Connection</h2>
                    <button type="button" onClick={onClose} className="text-gray-500 hover:text-white p-1.5 rounded-lg hover:bg-surface-elevated transition-all">
                        <X className="w-5 h-5" />
                    </button>
                </div>
                <form aria-label="Add connection" onSubmit={event => { event.preventDefault(); void handleAdd(); }} onKeyDown={event => { if (event.key === 'Enter' && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault(); }}>
                <div className="p-5 space-y-3">
                    {error && (
                        <ErrorNotice>{error}</ErrorNotice>
                    )}
                    <div>
                        <label className="block text-xs text-gray-500 mb-1.5 font-medium">Name</label>
                        <TextInput elevated
                            aria-label="Name" type="text" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
                            placeholder="Bot Server 1" disabled={isValidating} autoFocus
                        />
                    </div>
                    <div>
                        <label className="block text-xs text-gray-500 mb-1.5 font-medium">URL</label>
                        <TextInput elevated className="font-mono"
                            aria-label="URL" type="text" value={form.url} onChange={e => setForm(f => ({ ...f, url: e.target.value }))}
                            placeholder="http://localhost:8000" disabled={isValidating}
                        />
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                        <div>
                            <label className="block text-xs text-gray-500 mb-1.5 font-medium">Username</label>
                            <TextInput elevated
                                aria-label="Username" type="text" value={form.username} onChange={e => setForm(f => ({ ...f, username: e.target.value }))}
                                disabled={isValidating}
                            />
                        </div>
                        <div>
                            <label className="block text-xs text-gray-500 mb-1.5 font-medium">Password</label>
                            <TextInput elevated
                                aria-label="Password" type="password" value={form.password} onChange={e => setForm(f => ({ ...f, password: e.target.value }))}
                                disabled={isValidating}
                            />
                        </div>
                    </div>
                </div>
                <div className="p-4 border-t border-border-subtle flex justify-end gap-2">
                    <ActionButton variant="quiet" type="button" onClick={onClose} disabled={isValidating} className="px-4 py-2 text-sm rounded-lg">
                        Cancel
                    </ActionButton>
                    <ActionButton variant="primary" type="submit" disabled={isValidating} className="px-4 py-2 text-sm rounded-lg flex items-center gap-2">
                        {isValidating && <Loader2 className="w-3 h-3 animate-spin" />}
                        {isValidating ? 'Verifying...' : 'Save'}
                    </ActionButton>
                </div>
                </form>
            </Card>
        </div>
    );
};

// --- Dashboard ---

export const Dashboard = () => {
    const { bots, fetchBots, connectionStatuses, streamStatuses, accountSummaries, startPolling, stopPolling, isLoading } = useBotStore();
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

    return (
        <DashboardView
            sortedConnections={sortedConnections}
            bots={bots}
            connectionStatuses={connectionStatuses}
            streamStatuses={streamStatuses}
            accountSummaries={accountSummaries}
            isLoading={isLoading}
            onAdd={() => setShowAddModal(true)}
            onRefresh={() => fetchBots()}
            onRemove={removeConnection}
            onRename={(id, name) => updateConnection(id, { name })}
            onReorder={setConnectionOrder}
            navigate={navigate}
        >
            {showAddModal && <AddConnectionModal onClose={() => setShowAddModal(false)} />}
        </DashboardView>
    );
};
