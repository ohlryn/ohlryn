import { useEffect, useState } from 'react';
import { AlertTriangle, Search, Star, X } from 'lucide-react';
import type { BotConnection } from '../store/connectionStore';
import type { AccountOrderObservation, ManualInstrumentRow, ManualSection } from '../types';
import { searchManualInstruments } from '../services/api';
import { fmt, qty, openAccountOrder } from './model';
import { useVenue } from '../hooks/useVenue';

interface Props {
    connection: BotConnection;
    section: ManualSection;
    selected: string;
    onSelect: (instrument: string) => void;
    onWatch: (instrument: string, watch: boolean) => void;
    onCancelOrder: (clientOrderId: string) => void;
    onCancelExternal?: (order: AccountOrderObservation) => void;
    onReview: () => void;
}

/** The operator's account at a glance, their positions, a search and their watchlist. */
export const ManualSidebar = ({ connection, section, selected, onSelect, onWatch, onCancelOrder, onCancelExternal, onReview }: Props) => {
    const [query, setQuery] = useState('');
    const [found, setFound] = useState<ManualInstrumentRow[]>([]);
    // A cash account has no leverage, and what a holding ties up is its cost.
    const { cashAccount } = useVenue(connection.id);
    const account = section.account;
    const wallet = account?.wallet ?? null;
    const margin = section.holdings.reduce((sum, h) => sum + (h.average_price * h.amount) / Math.max(h.leverage, 1), 0);
    const risk = section.holdings.reduce((sum, h) => sum + Math.max(h.risk.amount ?? 0, 0), 0);
    const watchlist = section.watchlist ?? [];
    const held = new Set(section.holdings.map(h => h.instrument_id));
    const orders = section.orders ?? [];
    const external = (section.account_orders ?? []).filter(order => openAccountOrder(order)
        && ['manual', 'uncertain', 'venue_system'].includes(order.owner)
        && !orders.some(owned => owned.client_order_id === order.client_order_id));

    useEffect(() => {
        if (!query.trim()) return;
        const controller = new AbortController();
        const timer = setTimeout(() => {
            searchManualInstruments(connection, query, controller.signal).then(setFound).catch(() => setFound([]));
        }, 200);
        return () => { clearTimeout(timer); controller.abort(); };
    }, [connection, query]);

    const row = (instrument: string, note?: string) => {
        const watched = watchlist.includes(instrument);
        return (
            <div
                key={instrument}
                role="button"
                tabIndex={0}
                onClick={() => { onSelect(instrument); setQuery(''); }}
                onKeyDown={event => { if (event.key === 'Enter') onSelect(instrument); }}
                className={`group px-3 py-2 rounded-lg flex justify-between items-center cursor-pointer text-[12.5px] ${instrument === selected ? 'bg-blue-500/15 text-blue-400 border border-blue-500/25' : 'text-gray-400 hover:bg-surface-elevated hover:text-gray-200 border border-transparent'}`}
            >
                <span className="flex items-center gap-2">
                    <button
                        type="button"
                        aria-label={watched ? `Remove ${instrument} from watchlist` : `Add ${instrument} to watchlist`}
                        onClick={event => { event.stopPropagation(); onWatch(instrument, !watched); }}
                        className={watched ? 'text-yellow-400' : 'text-gray-600 hover:text-gray-300'}
                    >
                        <Star className={`w-3.5 h-3.5 ${watched ? 'fill-yellow-400' : ''}`} />
                    </button>
                    {instrument}
                    {held.has(instrument) && <span className="text-[10px] px-1 rounded bg-violet-500/15 text-violet-300">held</span>}
                </span>
                {note && <span className="font-mono text-[11px] text-amber-400/80">{note}</span>}
            </div>
        );
    };

    return (
        <div className="w-80 flex flex-col border-r border-border-subtle bg-surface shrink-0 max-lg:hidden">
            <div className="p-4 border-b border-border-subtle">
                <h1 className="text-lg font-bold tracking-tight flex items-center gap-2">
                    Manual <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-300 border border-violet-500/25">{connection.name}</span>
                </h1>
                <div className="grid grid-cols-2 gap-2 mt-3 text-[11px]">
                    <div className="bg-surface-elevated rounded-lg px-2.5 py-2"><div className="text-gray-500">Wallet</div><div className="font-mono text-white">{fmt(wallet)}</div></div>
                    <div className="bg-surface-elevated rounded-lg px-2.5 py-2"><div className="text-gray-500">Available</div><div className="font-mono text-white">{fmt(account?.available)}</div></div>
                    <div className="bg-surface-elevated rounded-lg px-2.5 py-2"><div className="text-gray-500">{cashAccount ? 'Manual cost' : 'Manual margin'}</div><div className="font-mono text-white">{fmt(margin)}</div></div>
                    <div className="bg-surface-elevated rounded-lg px-2.5 py-2">
                        <div className="text-gray-500">Manual SL risk</div>
                        <div className={`font-mono ${wallet && risk / wallet >= 0.02 ? 'text-red-400' : 'text-amber-300'}`}>
                            {fmt(risk)}{wallet ? ` · ${((risk / wallet) * 100).toFixed(2)}%` : ''}
                        </div>
                    </div>
                </div>
            </div>
            {section.residuals.length > 0 && (
                <button type="button" onClick={onReview} className="px-4 py-2.5 border-b border-amber-500/20 bg-amber-500/5 text-left">
                    <span className="flex items-center gap-2 text-xs text-amber-400">
                        <AlertTriangle className="w-3.5 h-3.5 shrink-0" aria-hidden />
                        {section.residuals.length} unexplained difference — review
                    </span>
                </button>
            )}
            <div className="flex-1 overflow-y-auto border-b border-border-subtle p-3">
                <h3 className="text-[10px] font-semibold text-gray-600 uppercase tracking-wider mb-3 px-2">Positions ({section.holdings.length})</h3>
                <div className="space-y-1">
                    {section.holdings.map(h => {
                        const pnl = h.unrealized_pnl ?? 0;
                        const margin = (h.average_price * h.amount) / Math.max(h.leverage, 1);
                        return (
                            <div
                                key={h.instrument_id}
                                role="button"
                                tabIndex={0}
                                onClick={() => onSelect(h.instrument_id)}
                                onKeyDown={event => { if (event.key === 'Enter') onSelect(h.instrument_id); }}
                                className={`w-full px-3.5 py-3 rounded-lg flex justify-between items-center cursor-pointer ${h.instrument_id === selected ? 'bg-blue-500/15 text-blue-400 border border-blue-500/25 shadow-glow-sm' : 'hover:bg-surface-elevated text-gray-400 hover:text-gray-200 border border-transparent'}`}
                            >
                                <span className={`truncate mr-2 text-[13px] flex items-center gap-1.5 ${pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                                    <span className={`text-[10px] font-bold ${h.side === 'long' ? 'text-emerald-400' : 'text-red-400'}`}>{h.side === 'long' ? 'L' : 'S'}</span>
                                    <span className="min-w-0 flex flex-col">
                                        <span className="truncate">{h.instrument_id}</span>
                                        <span className="truncate font-mono text-[10px] leading-3 text-gray-500">#{h.position_id} · {qty(h.amount)}{cashAccount ? '' : ` · ${h.leverage}x`}</span>
                                    </span>
                                </span>
                                <span className={`text-xs font-mono font-medium px-2 py-0.5 rounded ${pnl >= 0 ? 'text-green-400 bg-green-500/10' : 'text-red-400 bg-red-500/10'}`}>
                                    {pnl >= 0 ? '+' : ''}{fmt(pnl)}
                                    {margin > 0 && <span className="opacity-60 ml-0.5">({((pnl / margin) * 100).toFixed(2)}%)</span>}
                                </span>
                            </div>
                        );
                    })}
                </div>
                <div className="mt-5 mb-2 px-1">
                    <label className="flex items-center gap-2 bg-surface-overlay border border-border-subtle rounded-lg px-2.5 focus-within:border-blue-500/50">
                        <Search className="w-3.5 h-3.5 text-gray-500" aria-hidden />
                        <input aria-label="Search symbol to trade" value={query} onChange={event => setQuery(event.target.value)} placeholder="Search symbol to trade" autoComplete="off" className="flex-1 min-w-0 bg-transparent py-1.5 text-xs text-white placeholder-gray-600 focus:outline-none" />
                    </label>
                </div>
                {query.trim() ? (
                    <div className="space-y-1">
                        {found.length
                            ? found.map(item => row(item.instrument_id, item.strategy_id ? (cashAccount ? 'strategy' : `strategy ${item.strategy_leverage ?? '?'}x`) : undefined))
                            : <div className="px-3 py-2 text-xs text-gray-600">No tradable symbol on this venue matches</div>}
                    </div>
                ) : (
                    <>
                        <h3 className="text-[10px] font-semibold text-gray-600 uppercase tracking-wider mt-3 mb-2 px-2">Watchlist ({watchlist.length})</h3>
                        <div className="space-y-1">
                            {watchlist.filter(item => !held.has(item)).map(item => row(item))}
                            {watchlist.length === 0 && <div className="px-3 py-2 text-xs text-gray-600">Star a symbol from search to keep it here</div>}
                        </div>
                    </>
                )}
            </div>
            <div className="h-[26%] bg-surface-elevated p-4 overflow-y-auto">
                <h2 className="text-xs font-semibold text-gray-400 uppercase tracking-wider mb-3">Open Orders</h2>
                <div className="space-y-1.5">
                    {orders.map(order => (
                        <div key={order.client_order_id} className="bg-surface-overlay border border-border-subtle p-2.5 rounded-lg text-xs flex justify-between items-center">
                            <div>
                                <span className={`${order.side === 'buy' ? 'text-green-400' : 'text-red-400'} font-semibold`}>{order.side.toUpperCase()}</span>
                                <span className="ml-1.5 text-gray-400">{order.order_type} · {order.instrument_id.split('/')[0]}</span>
                                <div className="text-gray-500 mt-0.5 font-mono">@{order.price ?? 'market'} ({qty(order.amount)}) · {order.status.toLowerCase()}</div>
                            </div>
                            <button type="button" aria-label="Cancel order" onClick={() => onCancelOrder(order.client_order_id)} className="p-0.5 rounded hover:bg-red-500/20 text-gray-600 hover:text-red-400">
                                <X className="w-3.5 h-3.5" />
                            </button>
                        </div>
                    ))}
                    {external.map(order => <div key={`${order.instrument_id}:${order.order_family}:${order.venue_order_id}`} className="bg-surface-overlay border border-border-subtle p-2.5 rounded-lg text-xs flex justify-between items-center gap-2">
                        <button type="button" onClick={() => onSelect(order.instrument_id)} className="min-w-0 text-left">
                            <span className={order.side === 'buy' ? 'text-green-400' : 'text-red-400'}>{order.side.toUpperCase()}</span>
                            <span className="ml-1.5 text-gray-400">{order.order_type} · {order.instrument_id.split('/')[0]}</span>
                            <div className="text-gray-500 font-mono mt-0.5">@{order.price || 'market'} ({order.close_position ? 'Account full' : qty(order.quantity - order.filled_quantity)})</div>
                            <div className="text-[10px] text-blue-300">Exchange · {order.status.replaceAll('_', ' ')}</div>
                        </button>
                        {onCancelExternal && order.owner === 'manual' && order.origin === 'venue_external' && order.cancel_fingerprint && !order.conditional_triggered && <button type="button" aria-label={`Cancel exchange order ${order.venue_order_id}`} onClick={() => onCancelExternal(order)} className="text-gray-500 hover:text-red-400"><X className="w-3.5 h-3.5" /></button>}
                    </div>)}
                    {!orders.length && !external.length && <div className="text-center text-gray-600 py-4 text-xs">No Active Orders</div>}
                </div>
            </div>
        </div>
    );
};
