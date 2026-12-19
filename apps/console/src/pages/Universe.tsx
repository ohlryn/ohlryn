import { UniversePageView } from './UniversePageView';
import { useCallback, useEffect, useRef, useState } from 'react';
import { getBots } from '../services/api';
import { useParams, useNavigate } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { UniverseView } from '../components/UniverseView';
import { usePolling } from '../hooks/usePolling';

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

    return (
        <UniversePageView connection={connection} navigate={navigate}>
            {connection && <UniverseView key={connection.id} connection={connection} isBotRunning={isBotRunning} />}
        </UniversePageView>
    );
};
