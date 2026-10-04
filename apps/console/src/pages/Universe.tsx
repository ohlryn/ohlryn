import { useCallback, useEffect, useRef, useState } from 'react';
import { getBots } from '../services/api';
import { useParams, useNavigate } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { UniverseView } from '../components/UniverseView';
import { usePolling } from '../hooks/usePolling';
import { ArrowLeft } from 'lucide-react';

export const Universe = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const navigate = useNavigate();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);

    const [trackedConnectionId, setTrackedConnectionId] = useState(connection?.id);
    const [isBotRunning, setIsBotRunning] = useState<boolean | null>(null);
    if (trackedConnectionId !== connection?.id) {
        setTrackedConnectionId(connection?.id);
        setIsBotRunning(null);
    }

    const abortRef = useRef<AbortController | null>(null);
    const refresh = useCallback(async () => {
        if (!connection) return;
        abortRef.current?.abort();
        const controller = new AbortController();
        abortRef.current = controller;
        try {
            const response = await getBots(connection, controller.signal);
            if (!controller.signal.aborted) setIsBotRunning(response.bots.some(bot => bot.is_running));
        } catch {
            if (!controller.signal.aborted) setIsBotRunning(null);
        }
    }, [connection]);
    // Visibility-aware like every other poller in the console: a hidden tab
    // schedules nothing (see usePolling), where this used to poll regardless.
    usePolling(refresh, 10000, !!connection, true);
    useEffect(() => () => abortRef.current?.abort(), []);

    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }


    return (
        <div className="p-8 max-w-7xl mx-auto">
            <button
                onClick={() => navigate('/')}
                className="flex items-center gap-2 text-gray-500 hover:text-white mb-6 transition-colors px-3 py-1.5 -ml-3 rounded-lg hover:bg-surface-elevated"
            >
                <ArrowLeft className="w-4 h-4" />
                <span className="text-sm">Back to Dashboard</span>
            </button>

            <div className="mb-6">
                <h1 className="text-2xl font-bold text-white tracking-tight">{connection.name}</h1>
                <p className="text-gray-500 text-sm mt-1">Cross-Sectional Universe</p>
            </div>

            <UniverseView key={connection.id} connection={connection} isBotRunning={isBotRunning} />
        </div>
    );
};
