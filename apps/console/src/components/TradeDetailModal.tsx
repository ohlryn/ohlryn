import type { TradeHistory } from '../types';
import { X, Clock, TrendingUp, TrendingDown, DollarSign, Database } from 'lucide-react';
import { format } from 'date-fns';
import { getStrategyEntries, riskPctOf } from '../utils/customData';
import { costColorClass, deriveCostSummary } from '../utils/cost';
import { OrderSlippage } from './OrderSlippage';
import { formatSlippage } from '../utils/slippage';
import { RiskManagementSection } from './RiskManagementSection';

interface TradeDetailModalProps {
    trade: TradeHistory;
    onClose: () => void;
}

const formatPctFromNotional = (value: number | null, price: number | null, amount: number): string => {
    if (value === null || price === null) return 'Unavailable';
    const notional = price * amount;
    if (notional === 0) return '0%';
    return `${((value / notional) * 100).toFixed(4)}%`;
};

const formatTradePct = (value: number | null, trade: TradeHistory): string => {
    if (value === null) return 'Unavailable';
    const entryNotional = trade.entry_price * trade.amount;
    const exitNotional = (trade.exit_price ?? trade.entry_price) * trade.amount;
    const totalNotional = entryNotional + exitNotional;
    if (totalNotional === 0) return '0%';
    return `${((value / totalNotional) * 100).toFixed(4)}%`;
};

export const TradeDetailModal = ({ trade, onClose }: TradeDetailModalProps) => {
    const riskPct = riskPctOf(trade);
    const riskPctEquity = trade.risk_pct_equity ?? undefined;
    const riskScale = trade.custom_data?.risk_scale as number | undefined;
    const customEntries = getStrategyEntries(trade.custom_data);
    const { funding: fundingFee, totalCosts, netPnl } = deriveCostSummary({
        pnl: trade.pnl,
        fees: trade.fees,
        funding: trade.funding_fee,
        totalCosts: trade.total_costs,
        netPnl: trade.net_pnl,
    });

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4 animate-fade-in">
            <div className="bg-surface border border-border-subtle rounded-2xl w-full max-w-2xl max-h-[90vh] flex flex-col shadow-card-hover animate-scale-in">
                {/* Header */}
                <div className="flex justify-between items-center p-6 border-b border-border-subtle">
                    <div>
                        <h2 className="text-xl font-bold text-white flex items-center gap-2">
                            {trade.side === 'LONG' ? (
                                <TrendingUp className="w-5 h-5 text-green-500" />
                            ) : (
                                <TrendingDown className="w-5 h-5 text-red-500" />
                            )}
                            {trade.pair}
                            <span className={`text-xs px-2 py-0.5 rounded-lg border ${trade.side === 'LONG' ? 'bg-green-500/10 text-green-400 border-green-500/20' : 'bg-red-500/10 text-red-400 border-red-500/20'
                                }`}>
                                {trade.side}
                            </span>
                            <span className="text-xs px-2 py-0.5 rounded-lg border bg-yellow-500/10 text-yellow-400 border-yellow-500/20">
                                {trade.leverage}x
                            </span>
                            {trade.custom_data?.risk_scale != null && (trade.custom_data.risk_scale as number) < 1.0 && (
                                <span className="text-xs px-2 py-0.5 rounded-lg border bg-yellow-500/10 text-yellow-400 border-yellow-500/20">
                                    Def {trade.custom_data.risk_scale as number}x
                                </span>
                            )}
                        </h2>
                        <span className="text-gray-500 text-sm">ID: {trade.trade_id}</span>
                    </div>
                    <button onClick={onClose} className="p-2 hover:bg-surface-elevated rounded-lg text-gray-500 hover:text-white transition-all">
                        <X className="w-5 h-5" />
                    </button>
                </div>

                {/* Content */}
                <div className="overflow-y-auto p-6 space-y-6">
                    {/* Summary Stats */}
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle hover:border-border-hover transition-colors">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Entry Price</label>
                            <span className="font-mono text-white text-sm">{trade.entry_price.toLocaleString()}</span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle hover:border-border-hover transition-colors">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Exit Price</label>
                            <span className="font-mono text-white text-sm">{trade.exit_price ? trade.exit_price.toLocaleString() : '-'}</span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle hover:border-border-hover transition-colors">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Amount</label>
                            <span className="font-mono text-white text-sm">{trade.amount}</span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle hover:border-border-hover transition-colors">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">PnL</label>
                            <div className={`${(trade.pnl || 0) >= 0 ? 'text-green-400' : 'text-red-400'} font-bold font-mono text-sm`}>
                                {trade.pnl ? trade.pnl.toLocaleString() : '-'}
                                <span className="text-xs ml-1 opacity-75">
                                    ({trade.pnl_pct ? trade.pnl_pct.toFixed(2) : '-'}%)
                                </span>
                            </div>
                        </div>
                    </div>

                    {/* Cost breakdown */}
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Fee</label>
                            <span className="font-mono text-yellow-400 text-sm">
                                {trade.fees?.toFixed(4) ?? 'Unavailable'}
                                <span className="text-xs text-gray-500 ml-1.5">
                                    ({formatTradePct(trade.fees, trade)})
                                </span>
                            </span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Funding</label>
                            <span className={`${costColorClass(fundingFee)} font-mono text-sm`}>
                                {fundingFee?.toFixed(4) ?? 'Unavailable'}
                            </span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Total Cost</label>
                            <span className={`${costColorClass(totalCosts)} font-mono text-sm`}>
                                {totalCosts?.toFixed(4) ?? 'Unavailable'}
                            </span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Net PnL</label>
                            <span className={`${netPnl === null ? 'text-gray-500' : netPnl >= 0 ? 'text-green-400' : 'text-red-400'} font-mono text-sm`}>
                                {netPnl?.toFixed(4) ?? 'Unavailable'}
                            </span>
                        </div>
                        <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                            <label title="Absolute price difference in quote currency; already included in fill PnL" className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Slippage</label>
                            <span className="font-mono text-yellow-400 text-sm">
                                {formatSlippage(trade.slippage, trade.slippage_availability, 4)}
                                <span className="text-xs text-gray-500 ml-1.5">
                                    ({trade.slippage_availability === 'available' && trade.slippage_pct != null ? `${trade.slippage_pct.toFixed(4)}%` : 'Unavailable'})
                                </span>
                            </span>
                        </div>
                    </div>

                    <div className="grid grid-cols-2 gap-4">
                        <div className="flex items-center gap-2 text-sm text-gray-300">
                            <Clock className="w-4 h-4 text-gray-600" />
                            <span className="text-gray-500">Entry:</span>
                            {format(new Date(trade.entry_time), 'yyyy-MM-dd HH:mm:ss')}
                        </div>
                        {trade.exit_time && (
                            <div className="flex items-center gap-2 text-sm text-gray-300">
                                <Clock className="w-4 h-4 text-gray-600" />
                                <span className="text-gray-500">Exit:</span>
                                {format(new Date(trade.exit_time), 'yyyy-MM-dd HH:mm:ss')}
                            </div>
                        )}
                        {trade.exit_reason && (
                            <div className="col-span-2 flex items-center gap-2 text-sm text-gray-300">
                                <span className="text-gray-500">Exit Reason:</span>
                                <span className="px-2 py-0.5 bg-surface-elevated border border-border-subtle rounded-lg text-xs">{trade.exit_reason}</span>
                            </div>
                        )}
                    </div>

                    {/* Risk Management — 시스템 데이터 */}
                    {(riskPct != null || riskPctEquity != null || (riskScale != null && riskScale < 1.0)) && (
                        <RiskManagementSection riskPct={riskPct} riskPctEquity={riskPctEquity} riskScale={riskScale} />
                    )}

                    {/* Custom Data — 전략 고유 데이터만 */}
                    {customEntries.length > 0 && (
                        <div data-testid="custom-data-section">
                            <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                                <Database className="w-4 h-4 text-blue-400" />
                                Custom Data
                            </h3>
                            <div className="bg-surface-elevated border border-border-subtle rounded-xl divide-y divide-border-subtle">
                                {customEntries.map(([key, value]) => (
                                    <div key={key} className="flex items-start justify-between px-4 py-2.5 gap-4">
                                        <span className="text-[11px] text-gray-500 uppercase tracking-wider font-medium shrink-0">{key}</span>
                                        <span className="font-mono text-gray-300 text-sm text-right break-all">
                                            {typeof value === 'object' && value !== null
                                                ? JSON.stringify(value)
                                                : String(value)}
                                        </span>
                                    </div>
                                ))}
                            </div>
                        </div>
                    )}

                    {/* Orders Table */}
                    <div>
                        <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                            <DollarSign className="w-4 h-4 text-blue-400" />
                            Order History
                        </h3>
                        {trade.orders && trade.orders.length > 0 ? (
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
                                        {trade.orders.map((order) => (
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
                            <div className="text-gray-600 text-sm bg-surface-elevated border border-border-subtle rounded-xl p-4 text-center">No detailed order data available.</div>
                        )}
                    </div>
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
