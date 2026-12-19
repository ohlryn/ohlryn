import { useVenue } from '../hooks/useVenue';
import { ConnectionDetailView } from './ConnectionDetailView';
import { useParams, useNavigate } from 'react-router-dom';
import { useEffect } from 'react';
import { useBotStore } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';

export const ConnectionDetail = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const navigate = useNavigate();
    const venue = useVenue(connectionId);
    const { bots, fetchBots, connectionStatuses, accountSummaries, isLoading } = useBotStore();
    const { connections } = useConnectionStore();

    const connection = connections.find(c => c.id === connectionId);
    const connectionBots = bots.filter(b => b.connectionId === connectionId);
    const connectionStatus = connectionId ? connectionStatuses[connectionId] : undefined;

    useEffect(() => {
        if (connectionId && !connectionStatus) void fetchBots();
    }, [connectionId, connectionStatus, fetchBots]);

    return <ConnectionDetailView
        unit={venue.unit}
        connection={connection}
        navigate={navigate}
        connectionStatuses={connectionStatuses}
        connectionId={connectionId}
        isLoading={isLoading}
        fetchBots={fetchBots}
        accountSummaries={accountSummaries}
        connectionBots={connectionBots}
    />;
};
