import { useParams, useNavigate } from 'react-router-dom';
import { useEffect } from 'react';
import { useBotStore } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';
import { BotCard } from '../components/BotCard';
import { ManualStrip } from '../components/ManualStrip';
import { botDetailRoute } from '../utils/botRoute';
import { ArrowLeft, BarChart3 } from 'lucide-react';
import { Card } from '../components/ui/Card';
import { RefreshButton } from '../components/ui/RefreshButton';
import { StatusDot } from '../components/ui/StatusDot';

export const ConnectionDetail = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const navigate = useNavigate();
    const { bots, fetchBots, connectionStatuses, accountSummaries, isLoading } = useBotStore();
    const { connections } = useConnectionStore();

    const connection = connections.find(c => c.id === connectionId);
    const connectionBots = bots.filter(b => b.connectionId === connectionId);
    const connectionStatus = connectionId ? connectionStatuses[connectionId] : undefined;

    useEffect(() => {
        if (connectionId && !connectionStatus) void fetchBots();
    }, [connectionId, connectionStatus, fetchBots]);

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

            <div className="flex justify-between items-center mb-8">
                <div>
                    <h1 className="text-3xl font-bold text-white mb-2 tracking-tight">{connection.name}</h1>
                    <div className="text-gray-500 text-sm flex items-center gap-2">
                        <StatusDot active={connectionStatuses[connection.id]?.status !== 'error'} />
                        {connection.url}
                        {connectionStatuses[connection.id]?.status === 'error' && (
                            <span className="text-red-400 text-xs">({connectionStatuses[connection.id]?.error})</span>
                        )}
                    </div>
                </div>
                <div className="flex items-center gap-2">
                    <button
                        onClick={() => navigate(`/performance/${connectionId}`)}
                        className="flex items-center gap-2 px-3 py-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg text-sm text-gray-400 hover:text-white transition-all hover:border-border-hover"
                    >
                        <BarChart3 className="w-4 h-4" />
                        Performance
                    </button>
                    <RefreshButton loading={isLoading} onClick={() => fetchBots()} />
                </div>
            </div>

            <div className="mb-5">
                <ManualStrip
                    summary={connectionId ? accountSummaries[connectionId]?.manual : null}
                    onOpen={() => navigate(`/manual/${connectionId}`)}
                />
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
                {connectionBots.map((bot) => (
                    <BotCard
                        key={`${bot.connectionId}-${bot.pair}-${bot.config_name}`}
                        bot={bot}
                        onClick={() => navigate(botDetailRoute(bot))}
                    />
                ))}
            </div>

            {!isLoading && connectionBots.length === 0 && (
                <Card className="text-center text-gray-600 mt-16 p-8 max-w-md mx-auto">
                    No active bots found on this connection.
                </Card>
            )}
        </div>
    );
};
