import { useState, useEffect } from 'react';
import type { Position } from '../types';
import { PositionDetailModal } from './PositionDetailModal';
import { Inbox } from 'lucide-react';
import { riskPctColorClass, formatRiskPct, riskPctOf } from '../utils/customData';
import { costColorClass } from '../utils/cost';
import { commandKey, failureOf, isPending, type CommandStates } from '../utils/commands';
import { CommandFailure } from './CommandFailure';
import { OriginChip } from './OriginChip';
import { DEFAULT_VENUE, type Venue } from '../utils/venue';
import { costEstimated, COST_ESTIMATED_LABEL, COST_ESTIMATED_TITLE, hasPnl, PNL_MISMATCH_LABEL, PNL_MISMATCH_TITLE } from '../utils/positionPnl';

interface PositionTableProps {
    venue?: Venue;
    positions: Position[];
    onClosePosition: (pair: string, strategyId?: string) => void;
    onCloseAll?: () => void;
    commands?: CommandStates;
}

export const PositionTable = ({ venue = DEFAULT_VENUE, positions, onClosePosition, onCloseAll, commands }: PositionTableProps) => {
    const closingAll = isPending(commands, commandKey.closeAll);
    // A cash account has no leverage to show and no funding to charge.
    const { cashAccount } = venue;
    const [selectedPosition, setSelectedPosition] = useState<Position | null>(null);
    const [confirmCloseAll, setConfirmCloseAll] = useState(false);
    const [confirmCloseKey, setConfirmCloseKey] = useState<string | null>(null);

    useEffect(() => {
        if (!confirmCloseAll) return;
        const timer = setTimeout(() => setConfirmCloseAll(false), 3000);
        return () => clearTimeout(timer);
    }, [confirmCloseAll]);

    useEffect(() => {
        if (!confirmCloseKey) return;
        const timer = setTimeout(() => setConfirmCloseKey(null), 3000);
        return () => clearTimeout(timer);
    }, [confirmCloseKey]);

    return (
        <div className="flex flex-col flex-1 min-h-0">
            <div className="flex-1 min-h-0 overflow-auto">
                <table className="w-full text-left text-xs text-gray-400">
                    <thead className="text-[11px] uppercase text-gray-500 sticky top-0 z-10 bg-surface-elevated border-b border-border-subtle">
                        <tr>
                            <th className="px-3 py-1.5 font-semibold">Pair</th>
                            <th className="px-3 py-1.5 font-semibold">Strategy</th>
                            <th className="px-3 py-1.5 font-semibold">Origin</th>
                            <th className="px-3 py-1.5 font-semibold">Side</th>
                            {!cashAccount && <th className="px-3 py-1.5 font-semibold">Lev</th>}
                            <th className="px-3 py-1.5 font-semibold">Avg Price</th>
                            <th className="px-3 py-1.5 font-semibold">Current Price</th>
                            <th className="px-3 py-1.5 font-semibold">Amount</th>
                            <th className="px-3 py-1.5 font-semibold">Stake</th>
                            <th className="px-3 py-1.5 font-semibold">Risk</th>
                            <th className="px-3 py-1.5 font-semibold">Unrealized PnL</th>
                            {!cashAccount && <th className="px-3 py-1.5 font-semibold">Funding</th>}
                            <th className="px-3 py-1.5 font-semibold">Entry Time</th>
                            <th className="px-3 py-1.5 font-semibold">
                                <div className="flex items-center gap-2">
                                    Action
                                    {positions.length > 0 && onCloseAll && (
                                        <button
                                            disabled={closingAll}
                                            onClick={() => {
                                                if (confirmCloseAll) {
                                                    setConfirmCloseAll(false);
                                                    onCloseAll();
                                                } else {
                                                    setConfirmCloseAll(true);
                                                }
                                            }}
                                            className={`text-[10px] transition-colors normal-case font-normal px-1.5 py-0.5 rounded disabled:opacity-60 disabled:cursor-not-allowed ${
                                                confirmCloseAll
                                                    ? 'text-white bg-red-500 hover:bg-red-400'
                                                    : 'text-red-400 hover:text-red-300'
                                            }`}
                                        >
                                            {closingAll ? 'Closing…' : confirmCloseAll ? 'Confirm?' : 'Close All'}
                                        </button>
                                    )}
                                    <CommandFailure message={failureOf(commands, commandKey.closeAll)} className="normal-case font-normal max-w-60" />
                                </div>
                            </th>
                        </tr>
                    </thead>
                    <tbody>
                        {positions.length === 0 ? (
                            <tr>
                                <td colSpan={cashAccount ? 11 : 13} className="px-4 py-10 text-center">
                                    <Inbox className="w-8 h-8 text-gray-700 mx-auto mb-2" />
                                    <span className="text-gray-600 text-sm">No open positions</span>
                                </td>
                            </tr>
                        ) : (
                            positions.map((pos) => {
                                const rowKey = `${pos.pair}-${pos.strategy_id ?? 'single'}-${pos.side}`;
                                const closeKey = commandKey.closePosition(pos.pair, pos.strategy_id ?? undefined);
                                const closing = isPending(commands, closeKey);
                                return (
                                <tr key={rowKey} onClick={() => setSelectedPosition(pos)} className="border-b border-border-subtle table-row-hover cursor-pointer">
                                    <td className={`px-3 py-1.5 font-semibold ${!hasPnl(pos) ? 'text-amber-300' : pos.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                                        <div className="flex items-center gap-1.5">
                                            {pos.pair}
                                            {pos.is_managed === false && (
                                                <span className="text-[10px] font-normal px-1 py-0.5 rounded bg-gray-500/15 text-gray-400 border border-gray-500/20">
                                                    External
                                                </span>
                                            )}
                                        </div>
                                    </td>
                                    <td className="px-3 py-1.5">
                                        {pos.strategy_id ? (
                                            <span className="font-mono text-[11px] px-1.5 py-0.5 rounded bg-blue-500/10 text-blue-300 border border-blue-500/20">
                                                {pos.strategy_id}
                                            </span>
                                        ) : (
                                            <span className="text-gray-600">-</span>
                                        )}
                                    </td>
                                    <td className="px-3 py-1.5"><OriginChip origin={pos.entry_origin} /></td>
                                    <td className={`px-3 py-1.5 font-semibold ${pos.side === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                                        {pos.side}
                                    </td>
                                    {!cashAccount && <td className="px-3 py-1.5 font-mono text-gray-500">{pos.leverage}x</td>}
                                    <td className="px-3 py-1.5 font-mono">{pos.entry_price.toFixed(4)}</td>
                                    <td className="px-3 py-1.5 font-mono">{pos.current_price.toFixed(4)}</td>
                                    <td className="px-3 py-1.5 font-mono">{pos.amount}</td>
                                    <td className="px-3 py-1.5 font-mono">{(Math.abs(pos.amount * pos.entry_price) / pos.leverage).toFixed(2)}</td>
                                    <td className="px-3 py-1.5 font-mono">
                                        {riskPctOf(pos) != null ? (
                                            <span className={riskPctColorClass(riskPctOf(pos) as number)}>
                                                {formatRiskPct(riskPctOf(pos) as number)}
                                            </span>
                                        ) : (
                                            <span className="text-gray-600">-</span>
                                        )}
                                    </td>
                                    {hasPnl(pos) ? (
                                        <td className={`px-3 py-1.5 font-mono ${pos.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                                            {pos.unrealized_pnl.toFixed(2)} ({pos.unrealized_pnl_pct.toFixed(2)}%)
                                            {costEstimated(pos) && (
                                                <span className="ml-1 text-[10px] text-amber-300" title={COST_ESTIMATED_TITLE}>{COST_ESTIMATED_LABEL}</span>
                                            )}
                                        </td>
                                    ) : (
                                        <td className="px-3 py-1.5 font-mono text-amber-300" title={PNL_MISMATCH_TITLE}>{PNL_MISMATCH_LABEL}</td>
                                    )}
                                    {!cashAccount && (
                                        <td className={`px-3 py-1.5 font-mono ${costColorClass(pos.funding_fee ?? null)}`}>
                                            {pos.funding_fee?.toFixed(4) ?? 'Unavailable'}
                                        </td>
                                    )}
                                    <td className="px-3 py-1.5 whitespace-nowrap">
                                        {new Date(pos.entry_time).toLocaleString('sv-SE', { hour12: false }).replaceAll('-', '/')}
                                    </td>
                                    <td className="px-3 py-1.5">
                                        <button
                                            disabled={closing}
                                            onClick={(e) => {
                                                e.stopPropagation();
                                                if (confirmCloseKey === rowKey) {
                                                    setConfirmCloseKey(null);
                                                    onClosePosition(pos.pair, pos.strategy_id ?? undefined);
                                                } else {
                                                    setConfirmCloseKey(rowKey);
                                                }
                                            }}
                                            className={`px-2.5 py-1 text-xs rounded-lg transition-all border disabled:opacity-60 disabled:cursor-not-allowed ${
                                                confirmCloseKey === rowKey
                                                    ? 'text-white bg-red-500 hover:bg-red-400 border-red-500'
                                                    : 'bg-red-500/15 hover:bg-red-500/25 text-red-400 border-red-500/20 hover:border-red-500/40'
                                            }`}
                                        >
                                            {closing ? 'Closing…' : confirmCloseKey === rowKey ? 'Confirm?' : 'Close'}
                                        </button>
                                        <CommandFailure message={failureOf(commands, closeKey)} className="mt-1 max-w-48" />
                                    </td>
                                </tr>
                                );
                            })
                        )}
                    </tbody>
                </table>
            </div>

            {selectedPosition && (
                <PositionDetailModal
                    venue={venue}
                    position={selectedPosition}
                    onClose={() => setSelectedPosition(null)}
                />
            )}
        </div>
    );
};
