import { useState, useEffect } from 'react';
import type { GridOrder } from '../types';
import { Inbox } from 'lucide-react';
import { commandKey, failureOf, isPending, type CommandStates } from '../utils/commands';
import { CommandFailure } from './CommandFailure';

interface GridOrderTableProps {
    orders: GridOrder[];
    onCancelOrder?: (pair: string, orderId: string) => void;
    onCancelAll?: () => void;
    commands?: CommandStates;
}

export const GridOrderTable = ({ orders, onCancelOrder, onCancelAll, commands }: GridOrderTableProps) => {
    const [confirming, setConfirming] = useState(false);
    const cancellingAll = isPending(commands, commandKey.cancelGridOrders);

    useEffect(() => {
        if (!confirming) return;
        const timer = setTimeout(() => setConfirming(false), 3000);
        return () => clearTimeout(timer);
    }, [confirming]);

    return (
        <div className="flex flex-col h-full">
            <div className="flex-1 overflow-auto">
                <table className="w-full text-left text-sm text-gray-400">
                    <thead className="text-[11px] uppercase text-gray-500 sticky top-0 z-10 bg-surface-elevated border-b border-border-subtle">
                        <tr>
                            <th className="px-4 py-2.5 font-semibold">Pair</th>
                            <th className="px-4 py-2.5 font-semibold">Level</th>
                            <th className="px-4 py-2.5 font-semibold">Side</th>
                            <th className="px-4 py-2.5 font-semibold">Price</th>
                            <th className="px-4 py-2.5 font-semibold">Amount</th>
                            <th className="px-4 py-2.5 font-semibold">Order ID</th>
                            {onCancelOrder && (
                                <th className="px-4 py-2.5 font-semibold">
                                    <div className="flex items-center gap-2">
                                        Action
                                        {orders.length > 0 && onCancelAll && (
                                            <button
                                                disabled={cancellingAll}
                                                onClick={() => {
                                                    if (confirming) {
                                                        setConfirming(false);
                                                        onCancelAll();
                                                    } else {
                                                        setConfirming(true);
                                                    }
                                                }}
                                                className={`text-[10px] transition-colors normal-case font-normal px-1.5 py-0.5 rounded disabled:opacity-60 disabled:cursor-not-allowed ${
                                                    confirming
                                                        ? 'text-white bg-red-500 hover:bg-red-400'
                                                        : 'text-red-400 hover:text-red-300'
                                                }`}
                                            >
                                                {cancellingAll ? 'Cancelling…' : confirming ? 'Confirm?' : 'Cancel All'}
                                            </button>
                                        )}
                                        <CommandFailure message={failureOf(commands, commandKey.cancelGridOrders)} className="normal-case font-normal max-w-60" />
                                    </div>
                                </th>
                            )}
                        </tr>
                    </thead>
                    <tbody>
                        {orders.length === 0 ? (
                            <tr>
                                <td colSpan={onCancelOrder ? 7 : 6} className="px-4 py-10 text-center">
                                    <Inbox className="w-8 h-8 text-gray-700 mx-auto mb-2" />
                                    <span className="text-gray-600 text-sm">No active grid orders</span>
                                </td>
                            </tr>
                        ) : (
                            orders.map((order) => {
                                const cancelKey = commandKey.cancelOrder(order.pair ?? '', order.order_id);
                                const cancelling = isPending(commands, cancelKey);
                                return (
                                <tr key={order.order_id} className="border-b border-border-subtle table-row-hover">
                                    <td className="px-4 py-2.5 font-semibold text-blue-400">{order.pair || '-'}</td>
                                    <td className="px-4 py-2.5">{order.level}</td>
                                    <td className={`px-4 py-2.5 font-semibold ${order.side === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                                        {order.side}
                                    </td>
                                    <td className="px-4 py-2.5 font-mono">{order.price.toFixed(4)}</td>
                                    <td className="px-4 py-2.5 font-mono">{order.amount}{order.amount_unit === "base" && order.pair ? ` ${order.pair.split("/")[0]}` : ""}</td>
                                    <td className="px-4 py-2.5 text-xs text-gray-600 font-mono">{order.order_id}</td>
                                    {onCancelOrder && (
                                        <td className="px-4 py-2.5">
                                            <button
                                                disabled={cancelling}
                                                onClick={() => order.pair && onCancelOrder(order.pair, order.order_id)}
                                                className="px-2.5 py-1 bg-red-500/15 hover:bg-red-500/25 text-red-400 text-xs rounded-lg transition-all border border-red-500/20 hover:border-red-500/40 disabled:opacity-60 disabled:cursor-not-allowed"
                                            >
                                                {cancelling ? 'Cancelling…' : 'Cancel'}
                                            </button>
                                            <CommandFailure message={failureOf(commands, cancelKey)} className="mt-1 max-w-48" />
                                        </td>
                                    )}
                                </tr>
                                );
                            })
                        )}
                    </tbody>
                </table>
            </div>
        </div>
    );
};
