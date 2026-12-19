import { useState, useMemo } from 'react';
import type { TradeHistory } from '../types';
import { TradeDetailModal } from './TradeDetailModal';
import { Inbox, ChevronDown } from 'lucide-react';
import { riskPctColorClass, formatRiskPct, riskPctOf } from '../utils/customData';
import { costColorClass, deriveCostSummary } from '../utils/cost';
import { OriginChip } from './OriginChip';
import { DEFAULT_VENUE, type Venue } from '../utils/venue';

interface TradeHistoryTableProps {
    venue?: Venue;
    trades: TradeHistory[];
    hasMore?: boolean;
    onLoadAll?: () => void;
}

export const TradeHistoryTable = ({ venue = DEFAULT_VENUE, trades, hasMore, onLoadAll }: TradeHistoryTableProps) => {
    const [selectedTrade, setSelectedTrade] = useState<TradeHistory | null>(null);
    // A cash account has no leverage to show and no funding to charge.
    const { cashAccount } = venue;
    const [selectedPair, setSelectedPair] = useState<string>('all');

    const pairs = useMemo(() => {
        const unique = [...new Set(trades.map(t => t.pair))];
        unique.sort();
        return unique;
    }, [trades]);

    const filteredTrades = useMemo(() => {
        if (selectedPair === 'all') return trades;
        return trades.filter(t => t.pair === selectedPair);
    }, [trades, selectedPair]);

    return (
        <div className="flex flex-col h-full">
            <div className="px-4 py-2.5 border-b border-border-subtle bg-surface-elevated flex items-center justify-between">
                <div className="flex items-center gap-2">
                    <h2 className="text-sm font-semibold text-gray-300">Trade History</h2>
                    {hasMore && onLoadAll && (
                        <button
                            onClick={onLoadAll}
                            className="px-2 py-0.5 text-[11px] font-medium text-blue-400 hover:text-blue-300 bg-blue-500/10 hover:bg-blue-500/20 rounded transition-colors"
                        >
                            Load All
                        </button>
                    )}
                </div>
                {pairs.length > 1 && (
                    <div className="relative">
                        <select
                            value={selectedPair}
                            onChange={(e) => setSelectedPair(e.target.value)}
                            className="appearance-none bg-surface border border-border-subtle rounded-lg pl-3 pr-7 py-1 text-xs text-gray-300 font-medium focus:outline-none focus:border-blue-500/50 cursor-pointer hover:border-border-hover transition-colors"
                        >
                            <option value="all">All Pairs ({trades.length})</option>
                            {pairs.map(p => (
                                <option key={p} value={p}>{p} ({trades.filter(t => t.pair === p).length})</option>
                            ))}
                        </select>
                        <ChevronDown className="w-3 h-3 text-gray-500 absolute right-2 top-1/2 -translate-y-1/2 pointer-events-none" />
                    </div>
                )}
            </div>
            <div className="flex-1 overflow-auto">
                <table className="w-full text-left text-sm text-gray-400">
                    <thead className="text-[11px] uppercase text-gray-500 sticky top-0 z-10 bg-surface-elevated border-b border-border-subtle">
                        <tr>
                            <th className="px-4 py-2.5 font-semibold">Time</th>
                            <th className="px-4 py-2.5 font-semibold">Pair</th>
                            <th className="px-4 py-2.5 font-semibold">Strategy</th>
                            <th className="px-4 py-2.5 font-semibold">Side</th>
                            {!cashAccount && <th className="px-4 py-2.5 font-semibold">Lev</th>}
                            <th className="px-4 py-2.5 font-semibold">Entry Price</th>
                            <th className="px-4 py-2.5 font-semibold">Exit Price</th>
                            <th className="px-4 py-2.5 font-semibold">Amount</th>
                            <th className="px-4 py-2.5 font-semibold">PnL</th>
                            <th className="px-4 py-2.5 font-semibold">Risk</th>
                            <th className="px-4 py-2.5 font-semibold">Fees</th>
                            {!cashAccount && <th className="px-4 py-2.5 font-semibold">Funding</th>}
                            <th className="px-4 py-2.5 font-semibold">Net</th>
                            <th className="px-4 py-2.5 font-semibold">Exit Reason</th>
                            <th className="px-4 py-2.5 font-semibold">Entry Origin</th>
                            <th className="px-4 py-2.5 font-semibold">Exit Origin</th>
                        </tr>
                    </thead>
                    <tbody>
                        {filteredTrades.length === 0 ? (
                            <tr>
                                <td colSpan={cashAccount ? 14 : 16} className="px-4 py-10 text-center">
                                    <Inbox className="w-8 h-8 text-gray-700 mx-auto mb-2" />
                                    <span className="text-gray-600 text-sm">No trades found</span>
                                </td>
                            </tr>
                        ) : (
                            filteredTrades.map((trade) => {
                                const { funding: fundingFee, netPnl } = deriveCostSummary({
                                    pnl: trade.pnl,
                                    fees: trade.fees,
                                    funding: trade.funding_fee,
                                    totalCosts: trade.total_costs,
                                    netPnl: trade.net_pnl,
                                });

                                return (
                                    <tr
                                        key={trade.trade_id ?? `${trade.pair}-${trade.strategy_id ?? 'single'}-${trade.entry_time}`}
                                        onClick={() => setSelectedTrade(trade)}
                                        className="border-b border-border-subtle table-row-hover cursor-pointer"
                                    >
                                    <td className="px-4 py-2.5 whitespace-nowrap">
                                        {new Date(trade.entry_time).toLocaleString()}
                                    </td>
                                    <td className={`px-4 py-2.5 font-semibold ${(trade.pnl || 0) > 0 ? 'text-green-400' : (trade.pnl || 0) < 0 ? 'text-red-400' : 'text-gray-400'}`}>
                                        {trade.pair}
                                    </td>
                                    <td className="px-4 py-2.5 font-mono text-[11px] text-gray-500">
                                        {trade.strategy_id || '-'}
                                    </td>
                                    <td className={`px-4 py-2.5 font-semibold ${trade.side === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                                        {trade.side}
                                    </td>
                                    {!cashAccount && <td className="px-4 py-2.5 font-mono text-gray-500">{trade.leverage}x</td>}
                                    <td className="px-4 py-2.5 font-mono">{trade.entry_price.toFixed(4)}</td>
                                    <td className="px-4 py-2.5 font-mono">{trade.exit_price?.toFixed(4) || '-'}</td>
                                    <td className="px-4 py-2.5 font-mono">{trade.amount}</td>
                                    <td className={`px-4 py-2.5 font-mono ${(trade.pnl || 0) > 0 ? 'text-green-400' : (trade.pnl || 0) < 0 ? 'text-red-400' : 'text-gray-400'
                                        }`}>
                                        {trade.pnl ? `${trade.pnl.toFixed(2)} (${trade.pnl_pct?.toFixed(2)}%)` : '-'}
                                    </td>
                                    <td className="px-4 py-2.5 font-mono">
                                        {riskPctOf(trade) != null ? (
                                            <span className={riskPctColorClass(riskPctOf(trade) as number)}>
                                                {formatRiskPct(riskPctOf(trade) as number)}
                                            </span>
                                        ) : (
                                            <span className="text-gray-600">-</span>
                                        )}
                                    </td>
                                    <td className="px-4 py-2.5 font-mono text-yellow-400">{trade.fees?.toFixed(4) ?? 'Unavailable'}</td>
                                    {!cashAccount && <td className={`px-4 py-2.5 font-mono ${costColorClass(fundingFee)}`}>{fundingFee?.toFixed(4) ?? 'Unavailable'}</td>}
                                    <td className={`px-4 py-2.5 font-mono ${netPnl === null ? 'text-gray-500' : netPnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                                        {netPnl?.toFixed(2) ?? 'Unavailable'}
                                    </td>
                                    <td className="px-4 py-2.5">{trade.exit_reason || '-'}</td>
                                    <td className="px-4 py-2.5"><OriginChip origin={trade.entry_origin} /></td>
                                    <td className="px-4 py-2.5"><OriginChip origin={trade.exit_origin} /></td>
                                    </tr>
                                );
                            })
                        )}
                    </tbody>
                </table>
            </div>

            {selectedTrade && (
                <TradeDetailModal
                    venue={venue}
                    trade={selectedTrade}
                    onClose={() => setSelectedTrade(null)}
                />
            )}
        </div>
    );
};
