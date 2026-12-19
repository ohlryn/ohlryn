import type { Position } from '../types';
import { X, TrendingUp, TrendingDown, Clock, DollarSign, Database } from 'lucide-react';
import { format } from 'date-fns';
import { getStrategyEntries, riskPctOf } from '../utils/customData';
import { costColorClass } from '../utils/cost';
import { OrderSlippage } from './OrderSlippage';
import { RiskManagementSection } from './RiskManagementSection';
import { DEFAULT_VENUE, type Venue } from '../utils/venue';
import { costEstimated, COST_ESTIMATED_LABEL, COST_ESTIMATED_TITLE, hasPnl, PNL_MISMATCH_LABEL, PNL_MISMATCH_TITLE } from '../utils/positionPnl';

interface PositionDetailModalProps {
    venue?: Venue;
    position: Position;
    onClose: () => void;
}

const formatPctFromNotional = (value: number | null, price: number | null, amount: number): string => {
    if (value === null || price === null) return 'Unavailable';
    const notional = price * amount;
    if (notional === 0) return '0%';
    return `${((value / notional) * 100).toFixed(4)}%`;
};

export const PositionDetailModal = ({ venue = DEFAULT_VENUE, position: pos, onClose }: PositionDetailModalProps) => {
    const isLong = pos.side === 'LONG';
    const isPnlPositive = (pos.unrealized_pnl ?? 0) >= 0;
    const riskPct = riskPctOf(pos);
    // A cash account has no leverage to show and no funding to charge.
    const { cashAccount } = venue;
    const riskPctEquity = pos.risk_pct_equity ?? undefined;
    const customEntries = getStrategyEntries(pos.custom_data);

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4 animate-fade-in">
            <div className="bg-surface border border-border-subtle rounded-2xl w-full max-w-2xl max-h-[90vh] flex flex-col shadow-card-hover animate-scale-in">
                {/* Header */}
                <div className="flex justify-between items-center p-6 border-b border-border-subtle">
                    <div>
                        <h2 className="text-xl font-bold text-white flex items-center gap-2">
                            {isLong ? (
                                <TrendingUp className="w-5 h-5 text-green-500" />
                            ) : (
                                <TrendingDown className="w-5 h-5 text-red-500" />
                            )}
                            {pos.pair}
                            <span className={`text-xs px-2 py-0.5 rounded-lg border ${isLong ? 'bg-green-500/10 text-green-400 border-green-500/20' : 'bg-red-500/10 text-red-400 border-red-500/20'}`}>
                                {pos.side}
                            </span>
                            {!cashAccount && (
                                <span className="text-xs px-2 py-0.5 rounded-lg border bg-blue-500/10 text-blue-400 border-blue-500/20">
                                    {pos.leverage}x
                                </span>
                            )}
                            {pos.strategy_id && (
                                <span className="text-xs px-2 py-0.5 rounded-lg border bg-surface-elevated text-gray-300 border-border-subtle font-mono">
                                    {pos.strategy_id}
                                </span>
                            )}
                        </h2>
                        <span className="text-gray-500 text-sm">
                            Opened {format(new Date(pos.entry_time), 'yyyy-MM-dd HH:mm:ss')}
                        </span>
                    </div>
                    <button onClick={onClose} className="p-2 hover:bg-surface-elevated rounded-lg text-gray-500 hover:text-white transition-all">
                        <X className="w-5 h-5" />
                    </button>
                </div>

                {/* Content */}
                <div className="overflow-y-auto p-6 space-y-6">
                    {/* PnL Banner */}
                    <div className={`p-4 rounded-xl border ${isPnlPositive ? 'bg-green-500/5 border-green-500/20' : 'bg-red-500/5 border-red-500/20'}`}>
                        <label className="text-[10px] text-gray-500 block mb-1 uppercase tracking-wider font-medium">
                            Unrealized PnL
                            {costEstimated(pos) && (
                                <span className="ml-2 normal-case text-amber-300" title={COST_ESTIMATED_TITLE}>{COST_ESTIMATED_LABEL}</span>
                            )}
                        </label>
                        {hasPnl(pos) ? (
                            <div className={`text-2xl font-bold font-mono ${isPnlPositive ? 'text-green-400' : 'text-red-400'}`}>
                                {isPnlPositive ? '+' : ''}{pos.unrealized_pnl.toFixed(2)}
                                <span className="text-base ml-2 opacity-75">
                                    ({isPnlPositive ? '+' : ''}{pos.unrealized_pnl_pct.toFixed(2)}%)
                                </span>
                            </div>
                        ) : (
                            <div className="text-2xl font-bold font-mono text-amber-300" title={PNL_MISMATCH_TITLE}>{PNL_MISMATCH_LABEL}</div>
                        )}
                    </div>

                    {/* Price Info */}
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Entry Price</label>
                            <span className="font-mono text-white text-sm">{pos.entry_price.toLocaleString()}</span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Current Price</label>
                            <span className="font-mono text-white text-sm">{pos.current_price.toLocaleString()}</span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Amount</label>
                            <span className="font-mono text-white text-sm">{pos.amount}</span>
                        </div>
                        {!cashAccount && (
                            <>
                                <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                                    <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Leverage</label>
                                    <span className="font-mono text-white text-sm">{pos.leverage}x</span>
                                </div>
                                <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                                    <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Funding</label>
                                    <span className={`font-mono text-sm ${costColorClass(pos.funding_fee ?? null)}`}>{pos.funding_fee?.toFixed(4) ?? 'Unavailable'}</span>
                                </div>
                            </>
                        )}
                    </div>

                    {/* Risk Management */}
                    {(pos.stop_loss || pos.take_profit || riskPct != null || riskPctEquity != null) && (
                        <div>
                            <RiskManagementSection riskPct={riskPct} riskPctEquity={riskPctEquity}>
                                <div className={`p-3.5 rounded-xl border ${pos.stop_loss ? 'bg-red-500/5 border-red-500/20' : 'bg-surface-elevated border-border-subtle'}`}>
                                    <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Stop Loss</label>
                                    {pos.stop_loss ? (
                                        <div>
                                            <span className="font-mono text-red-400 text-sm">{pos.stop_loss.toLocaleString()}</span>
                                            <span className="text-xs text-gray-500 ml-2">
                                                ({(((pos.stop_loss - pos.entry_price) / pos.entry_price) * 100 * (isLong ? 1 : -1)).toFixed(2)}%)
                                            </span>
                                        </div>
                                    ) : (
                                        <span className="text-gray-600 text-sm">Not set</span>
                                    )}
                                </div>
                                <div className={`p-3.5 rounded-xl border ${pos.take_profit ? 'bg-green-500/5 border-green-500/20' : 'bg-surface-elevated border-border-subtle'}`}>
                                    <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Take Profit</label>
                                    {pos.take_profit ? (
                                        <div>
                                            <span className="font-mono text-green-400 text-sm">{pos.take_profit.toLocaleString()}</span>
                                            <span className="text-xs text-gray-500 ml-2">
                                                ({(((pos.take_profit - pos.entry_price) / pos.entry_price) * 100 * (isLong ? 1 : -1)).toFixed(2)}%)
                                            </span>
                                            {pos.take_profit_percent != null && (
                                                <span className="text-xs text-blue-400 ml-1">
                                                    · {(pos.take_profit_percent * 100).toFixed(0)}% close
                                                </span>
                                            )}
                                        </div>
                                    ) : (
                                        <span className="text-gray-600 text-sm">Not set</span>
                                    )}
                                </div>
                            </RiskManagementSection>
                        </div>
                    )}

                    {/* Timeline */}
                    <div>
                        <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                            <Clock className="w-4 h-4 text-blue-400" />
                            Details
                        </h3>
                        <div className="grid grid-cols-2 gap-3">
                            {pos.strategy_id && (
                                <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                                    <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Strategy</label>
                                    <span className="font-mono text-gray-300 text-sm">{pos.strategy_id}</span>
                                </div>
                            )}
                            <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                                <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Entry Time</label>
                                <span className="text-gray-300 text-sm">{format(new Date(pos.entry_time), 'yyyy-MM-dd HH:mm:ss')}</span>
                            </div>
                            <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                                <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Duration</label>
                                <span className="text-gray-300 text-sm">{formatDuration(new Date(pos.entry_time))}</span>
                            </div>
                        </div>
                    </div>

                    {/* Order History */}
                    <div>
                        <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                            <DollarSign className="w-4 h-4 text-blue-400" />
                            Order History
                        </h3>
                        {pos.orders && pos.orders.length > 0 ? (
                            <div className="overflow-x-auto rounded-xl border border-border-subtle">
                                <table className="w-full text-left text-sm text-gray-400">
                                    <thead className="bg-surface-elevated text-gray-500 uppercase text-[11px] border-b border-border-subtle">
                                        <tr>
                                            <th className="px-4 py-2.5 font-semibold">Time</th>
                                            <th className="px-4 py-2.5 font-semibold">Type</th>
                                            <th className="px-4 py-2.5 font-semibold">Side</th>
                                            <th className="px-4 py-2.5 font-semibold text-right">Price</th>
                                            <th className="px-4 py-2.5 font-semibold text-right">Amount</th>
                                            <th className="px-4 py-2.5 font-semibold text-right">Fee</th>
                                            <th className="px-4 py-2.5 font-semibold text-right">Slippage</th>
                                            <th className="px-4 py-2.5 font-semibold text-center">Tag</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-border-subtle">
                                        {pos.orders.map((order) => (
                                            <tr key={order.order_id} className="table-row-hover">
                                                <td className="px-4 py-2.5 whitespace-nowrap">
                                                    {format(new Date(order.timestamp), 'MM-dd HH:mm:ss')}
                                                </td>
                                                <td className="px-4 py-2.5">{order.type}</td>
                                                <td className={`px-4 py-2.5 font-semibold ${order.side === 'LONG' ? 'text-green-500' : 'text-red-500'}`}>
                                                    {order.side}
                                                </td>
                                                <td className="px-4 py-2.5 text-right font-mono">{order.price?.toLocaleString() ?? 'Unavailable'}</td>
                                                <td className="px-4 py-2.5 text-right font-mono">{order.amount}</td>
                                                <td className="px-4 py-2.5 text-right font-mono text-yellow-400 whitespace-nowrap">
                                                    {order.fees?.toFixed(4) ?? 'Unavailable'}
                                                    <span className="text-xs text-gray-500 ml-1">({formatPctFromNotional(order.fees, order.price, order.amount)})</span>
                                                </td>
                                                <td className="px-4 py-2.5 text-right font-mono text-yellow-400 whitespace-nowrap">
                                                    <OrderSlippage order={order} />
                                                </td>
                                                <td className="px-4 py-2.5 text-center">
                                                    {order.tag ? (
                                                        <span className="px-2 py-0.5 bg-surface-overlay border border-border-subtle rounded-lg text-xs">{order.tag}</span>
                                                    ) : '-'}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        ) : (
                            <div className="text-gray-600 text-sm bg-surface-elevated border border-border-subtle rounded-xl p-4 text-center">No order data available.</div>
                        )}
                    </div>

                    {/* Custom Data — 시스템 키(risk_pct)는 Risk Management에서 표시 */}
                    {customEntries.length > 0 && (
                        <div>
                            <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                                <Database className="w-4 h-4 text-blue-400" />
                                Custom Data
                            </h3>
                            <div className="bg-surface-elevated rounded-xl border border-border-subtle divide-y divide-border-subtle">
                                {customEntries.map(([key, value]) => (
                                    <div key={key} className="flex justify-between items-center px-4 py-2.5">
                                        <span className="text-gray-500 text-sm">{key}</span>
                                        <span className="font-mono text-white text-sm">
                                            {typeof value === 'object' ? JSON.stringify(value) : String(value)}
                                        </span>
                                    </div>
                                ))}
                            </div>
                        </div>
                    )}
                </div>

                {/* Footer */}
                <div className="p-4 border-t border-border-subtle flex justify-end">
                    <button
                        onClick={onClose}
                        className="px-4 py-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-xl text-white transition-all hover:border-border-hover"
                    >
                        Close
                    </button>
                </div>
            </div>
        </div>
    );
};

function formatDuration(entryDate: Date): string {
    const now = new Date();
    const diffMs = now.getTime() - entryDate.getTime();
    const diffMins = Math.floor(diffMs / 60000);

    if (diffMins < 60) return `${diffMins}m`;
    const hours = Math.floor(diffMins / 60);
    const mins = diffMins % 60;
    if (hours < 24) return `${hours}h ${mins}m`;
    const days = Math.floor(hours / 24);
    const remainHours = hours % 24;
    return `${days}d ${remainHours}h`;
}
