import { useState, useEffect, useCallback, useRef } from 'react';
import { RefreshCw, TrendingUp, TrendingDown } from 'lucide-react';
import { AxiosError } from 'axios';
import { getUniverse, type UniverseResponse, type UniverseEntry } from '../services/api';
import type { BotConnection } from '../store/connectionStore';
import { usePolling } from '../hooks/usePolling';

interface UniverseViewProps {
    connection: BotConnection;
    isBotRunning?: boolean | null;
}

function formatVolume(vol: number | null): string {
    if (vol === null) return '—';
    if (vol >= 1e9) return `$${(vol / 1e9).toFixed(1)}B`;
    if (vol >= 1e6) return `$${(vol / 1e6).toFixed(1)}M`;
    if (vol >= 1e3) return `$${(vol / 1e3).toFixed(0)}K`;
    return `$${vol.toFixed(0)}`;
}

export const UniverseView = ({ connection, isBotRunning = true }: UniverseViewProps) => {
    const [selectedStrategy, setSelectedStrategy] = useState<string | undefined>(undefined);
    const [data, setData] = useState<UniverseResponse | null>(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        try {
            const result = await getUniverse(connection, signal, selectedStrategy);
            if (signal?.aborted) return;
            setData(result);
            if (result.strategy_id && selectedStrategy !== result.strategy_id) setSelectedStrategy(result.strategy_id);
            setError(null);
        } catch (err: unknown) {
            if (signal?.aborted) return;
            if (err instanceof AxiosError && err.response?.status === 404) {
                setError('No cross-sectional engine');
            } else {
                setError(err instanceof AxiosError ? err.message : 'Failed to fetch');
            }
        } finally {
            if (!signal?.aborted) setLoading(false);
        }
    }, [connection, selectedStrategy]);

    // Each poll replaces the one before it, so a strategy switch drops the
    // answer for the strategy it left. Unmounting drops whatever is in flight.
    const pollAbortRef = useRef<AbortController | null>(null);
    const poll = useCallback(async () => {
        pollAbortRef.current?.abort();
        const controller = new AbortController();
        pollAbortRef.current = controller;
        await fetchData(controller.signal);
    }, [fetchData]);
    usePolling(poll, 30000, true, true);
    useEffect(() => () => { pollAbortRef.current?.abort(); }, []);

    if (loading) {
        return (
            <div className="bg-surface border border-border-subtle rounded-2xl p-6">
                <div className="flex items-center gap-2 text-gray-400">
                    <RefreshCw className="w-4 h-4 animate-spin" />
                    Loading universe...
                </div>
            </div>
        );
    }

    if (error) {
        return null;
    }

    if (!data) return null;

    const longs = data.entries.filter(e => e.side === 'LONG');
    const shorts = data.entries.filter(e => e.side === 'SHORT');

    return (
        <div className="bg-surface border border-border-subtle rounded-2xl overflow-hidden">
            {/* Header */}
            <div className="p-4 border-b border-border-subtle">
                <div>
                    <h3 className="text-white font-semibold text-sm">Universe</h3>
                    <p className="text-gray-500 text-xs mt-0.5">
                        {data.cached_pairs} pairs cached
                    </p>
                </div>

                {data.strategies && data.strategies.length > 0 && (
                    <label className="flex items-center gap-2 mt-3 text-xs text-gray-400">
                        Strategy
                        <select aria-label="Universe strategy" value={data.strategy_id ?? ''}
                            onChange={event => { setLoading(true); setSelectedStrategy(event.target.value); }}
                            className="bg-surface-elevated border border-border-subtle rounded px-2 py-1 text-white">
                            {data.strategies.map(strategy => <option key={strategy} value={strategy}>{strategy}</option>)}
                        </select>
                    </label>
                )}

                {/* Summary badges */}
                <div className="flex gap-2 mt-3">
                    <span className="px-2 py-0.5 bg-emerald-500/10 text-emerald-400 text-xs rounded-md border border-emerald-500/20">
                        {longs.length} Long
                    </span>
                    <span className="px-2 py-0.5 bg-red-500/10 text-red-400 text-xs rounded-md border border-red-500/20">
                        {shorts.length} Short
                    </span>
                    <span className="px-2 py-0.5 bg-gray-500/10 text-gray-400 text-xs rounded-md border border-gray-500/20">
                        {data.open_positions} Positions
                    </span>
                    {!isBotRunning && (
                        <span className="px-2 py-0.5 bg-red-500/10 text-red-400 text-xs rounded-md border border-red-500/20">
                            {isBotRunning === null ? 'Runtime status unavailable' : 'Bot Stopped'}
                        </span>
                    )}
                </div>
            </div>

            {/* Table */}
            <div className="overflow-x-auto">
                <table className="w-full text-xs">
                    <thead>
                        <tr className="text-gray-500 border-b border-border-subtle">
                            <th className="text-left px-4 py-2 font-medium">#</th>
                            <th className="text-left px-4 py-2 font-medium">Pair</th>
                            <th className="text-right px-4 py-2 font-medium">Score</th>
                            <th className="text-center px-4 py-2 font-medium">Side</th>
                            <th className="text-right px-4 py-2 font-medium">Volume (24h)</th>
                            <th className="text-center px-4 py-2 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody>
                        {data.entries.map((entry, i) => (
                            <UniverseRow key={entry.pair} entry={entry} rank={i + 1} />
                        ))}
                    </tbody>
                </table>
            </div>
        </div>
    );
};

function UniverseRow({ entry, rank }: { entry: UniverseEntry; rank: number }) {
    const basePair = entry.pair.split('/')[0];
    const scoreColor = entry.score !== null && entry.score > 0 ? 'text-emerald-400' : entry.score !== null && entry.score < 0 ? 'text-red-400' : 'text-gray-400';

    return (
        <tr className="border-b border-border-subtle/50 hover:bg-surface-elevated/50 transition-colors">
            <td className="px-4 py-2 text-gray-500 tabular-nums">{rank}</td>
            <td className="px-4 py-2 font-medium text-white">
                {basePair}
            </td>
            <td className={`px-4 py-2 text-right tabular-nums ${scoreColor}`}>
                {entry.score?.toFixed(4) ?? '—'}
            </td>
            <td className="px-4 py-2 text-center">
                {entry.side === 'LONG' && (
                    <span className="inline-flex items-center gap-1 text-emerald-400">
                        <TrendingUp className="w-3 h-3" /> L
                    </span>
                )}
                {entry.side === 'SHORT' && (
                    <span className="inline-flex items-center gap-1 text-red-400">
                        <TrendingDown className="w-3 h-3" /> S
                    </span>
                )}
                {!entry.side && <span className="text-gray-600">—</span>}
            </td>
            <td className="px-4 py-2 text-right text-gray-400 tabular-nums">
                {formatVolume(entry.avg_dollar_volume)}
            </td>
            <td className="px-4 py-2 text-center">
                {entry.is_position && (
                    <span className="inline-block w-2 h-2 rounded-full bg-emerald-400" />
                )}
            </td>
        </tr>
    );
}
