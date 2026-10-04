import { useState, useEffect, useCallback, useRef } from 'react';
import { RefreshCw, TrendingUp, TrendingDown, Clock, Zap, X, AlertTriangle } from 'lucide-react';
import { AxiosError } from 'axios';
import { getUniverse, triggerRebalance, type UniverseResponse, type UniverseEntry } from '../services/api';
import { getApiErrorDetail } from '../utils/errors';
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

function timeUntil(dateStr: string | null): string {
    if (!dateStr) return '—';
    const target = new Date(dateStr);
    const now = new Date();
    const diffMs = target.getTime() - now.getTime();
    const diffH = Math.floor(diffMs / (1000 * 60 * 60));
    const diffD = Math.floor(diffH / 24);
    const remainH = diffH % 24;
    if (diffMs < 0) return `${Math.abs(diffD)}d ago`;
    if (diffD === 0 && remainH === 0) return 'Soon';
    if (diffD === 0) return `${remainH}h`;
    if (diffD === 1) return `1d ${remainH}h`;
    return `${diffD}d ${remainH}h`;
}

// 확인 모달
function ConfirmModal({ message, onConfirm, onCancel }: {
    message: string;
    onConfirm: () => void;
    onCancel: () => void;
}) {
    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
            <div className="absolute inset-0 bg-black/60" onClick={onCancel} />
            <div className="relative bg-surface-elevated border border-border-subtle rounded-xl p-5 shadow-xl max-w-sm w-full mx-4">
                <div className="flex items-start gap-3 mb-4">
                    <AlertTriangle className="w-5 h-5 text-amber-400 shrink-0 mt-0.5" />
                    <p className="text-sm text-gray-200">{message}</p>
                </div>
                <div className="flex justify-end gap-2">
                    <button
                        onClick={onCancel}
                        className="px-3 py-1.5 text-xs text-gray-400 hover:text-white border border-border-subtle rounded-lg transition-colors"
                    >
                        Cancel
                    </button>
                    <button
                        onClick={onConfirm}
                        className="px-3 py-1.5 text-xs font-medium text-amber-400 border border-amber-500/30 rounded-lg bg-amber-500/10 hover:bg-amber-500/20 transition-colors"
                    >
                        Force Rebalance
                    </button>
                </div>
            </div>
        </div>
    );
}

// 인라인 알림 배너
function AlertBanner({ message, type, onClose }: {
    message: string;
    type: 'error' | 'success';
    onClose: () => void;
}) {
    const colors = type === 'error'
        ? 'bg-red-500/10 border-red-500/20 text-red-400'
        : 'bg-emerald-500/10 border-emerald-500/20 text-emerald-400';

    return (
        <div className={`mx-4 my-2 p-3 border rounded-lg flex items-center justify-between gap-3 ${colors}`}>
            <span className="text-xs">{message}</span>
            <button onClick={onClose} className="shrink-0 hover:opacity-70 transition-opacity">
                <X className="w-3.5 h-3.5" />
            </button>
        </div>
    );
}

export const UniverseView = ({ connection, isBotRunning = true }: UniverseViewProps) => {
    const [selectedStrategy, setSelectedStrategy] = useState<string | undefined>(undefined);
    const [data, setData] = useState<UniverseResponse | null>(null);
    const [loading, setLoading] = useState(true);
    const [triggering, setTriggering] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [confirmOpen, setConfirmOpen] = useState(false);
    const [alertMsg, setAlertMsg] = useState<{ text: string; type: 'error' | 'success' } | null>(null);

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

    // 알림 자동 닫기
    useEffect(() => {
        if (!alertMsg) return;
        const timer = setTimeout(() => setAlertMsg(null), 5000);
        return () => clearTimeout(timer);
    }, [alertMsg]);

    const handleForceRebalance = async () => {
        setConfirmOpen(false);
        setTriggering(true);
        try {
            await triggerRebalance(connection, data?.strategy_id);
            setAlertMsg({ text: 'Rebalance triggered. Updating in a few seconds...', type: 'success' });
            setTimeout(fetchData, 3000);
        } catch (err: unknown) {
            setAlertMsg({ text: getApiErrorDetail(err, 'Could not trigger rebalance'), type: 'error' });
        } finally {
            setTriggering(false);
        }
    };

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
    // 런타임이 강제 리밸런싱을 수행한다고 선언했을 때만 버튼을 누를 수 있게 둔다.
    // 눌러 봐야 명령이 거부되고, 그 거부를 "리밸런싱을 시도했다"로 읽을 여지가 생긴다.
    // 한 문자열만 차단하면 'unknown' 같은 새 어휘가 허용으로 통과하므로 allow-list로 읽는다.
    // 필드 자체가 없는 응답은 이 어휘를 모르는 legacy 백엔드이므로 기존 동작을 유지한다.
    const rebalanceSupported = data.availability ? data.availability.rebalance === 'available' : true;
    const canRebalance = isBotRunning && rebalanceSupported && !triggering;

    return (
        <>
        {confirmOpen && (
            <ConfirmModal
                message="Force rebalance now? This will close/open positions immediately."
                onConfirm={handleForceRebalance}
                onCancel={() => setConfirmOpen(false)}
            />
        )}
        <div className="bg-surface border border-border-subtle rounded-2xl overflow-hidden">
            {/* Header */}
            <div className="p-4 border-b border-border-subtle">
                <div className="flex items-center justify-between">
                    <div>
                        <h3 className="text-white font-semibold text-sm">Universe</h3>
                        <p className="text-gray-500 text-xs mt-0.5">
                            {data.rebal_date ? `Based on ${data.rebal_date}` : 'No data'}
                            {' · '}{data.cached_pairs} pairs cached
                        </p>
                    </div>
                    <div className="flex items-center gap-3">
                        <div className="flex items-center gap-1.5 text-xs text-gray-400">
                            <Clock className="w-3.5 h-3.5" />
                            Next: {timeUntil(data.next_rebalance)}
                        </div>
                        <button
                            onClick={() => canRebalance && setConfirmOpen(true)}
                            disabled={!canRebalance}
                            title={!rebalanceSupported ? 'This runtime does not support forced rebalancing' : isBotRunning === null ? 'Runtime status unavailable' : !isBotRunning ? 'Bot is stopped' : undefined}
                            className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium
                                       bg-amber-500/10 text-amber-400 border border-amber-500/20
                                       rounded-lg hover:bg-amber-500/20 transition-colors
                                       disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:bg-amber-500/10"
                        >
                            <Zap className="w-3.5 h-3.5" />
                            {triggering ? 'Triggering...' : 'Force Rebalance'}
                        </button>
                    </div>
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
                    {data.rebalanced_today && (
                        <span className="px-2 py-0.5 bg-blue-500/10 text-blue-400 text-xs rounded-md border border-blue-500/20">
                            Rebalanced Today
                        </span>
                    )}
                    {!isBotRunning && (
                        <span className="px-2 py-0.5 bg-red-500/10 text-red-400 text-xs rounded-md border border-red-500/20">
                            {isBotRunning === null ? 'Runtime status unavailable' : 'Bot Stopped'}
                        </span>
                    )}
                </div>
            </div>

            {/* Alert banner */}
            {alertMsg && (
                <AlertBanner
                    message={alertMsg.text}
                    type={alertMsg.type}
                    onClose={() => setAlertMsg(null)}
                />
            )}

            {/* Table */}
            <div className="overflow-x-auto">
                <table className="w-full text-xs">
                    <thead>
                        <tr className="text-gray-500 border-b border-border-subtle">
                            <th className="text-left px-4 py-2 font-medium">#</th>
                            <th className="text-left px-4 py-2 font-medium">Pair</th>
                            <th className="text-right px-4 py-2 font-medium">Score</th>
                            <th className="text-center px-4 py-2 font-medium">Side</th>
                            <th className="text-right px-4 py-2 font-medium">PnL</th>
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
        </>
    );
};

function UniverseRow({ entry, rank }: { entry: UniverseEntry; rank: number }) {
    const basePair = entry.pair.split('/')[0];
    const scoreColor = entry.score !== null && entry.score > 0 ? 'text-emerald-400' : entry.score !== null && entry.score < 0 ? 'text-red-400' : 'text-gray-400';

    return (
        <tr className={`border-b border-border-subtle/50 hover:bg-surface-elevated/50 transition-colors ${entry.sl_exited ? 'opacity-50' : ''}`}>
            <td className="px-4 py-2 text-gray-500 tabular-nums">{rank}</td>
            <td className={`px-4 py-2 font-medium ${entry.sl_exited ? 'text-gray-500 line-through' : 'text-white'}`}>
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
            <td className="px-4 py-2 text-right tabular-nums">
                {entry.unrealized_pnl_pct != null ? (
                    <span className={entry.unrealized_pnl_pct >= 0 ? 'text-emerald-400' : 'text-red-400'}>
                        {entry.unrealized_pnl_pct >= 0 ? '+' : ''}{entry.unrealized_pnl_pct.toFixed(2)}%
                    </span>
                ) : (
                    <span className="text-gray-600">—</span>
                )}
            </td>
            <td className="px-4 py-2 text-right text-gray-400 tabular-nums">
                {formatVolume(entry.avg_dollar_volume)}
            </td>
            <td className="px-4 py-2 text-center">
                {entry.is_position && (
                    <span className="inline-block w-2 h-2 rounded-full bg-emerald-400" />
                )}
                {entry.sl_exited && (
                    <span className="text-[10px] text-amber-400">SL</span>
                )}
            </td>
        </tr>
    );
}
