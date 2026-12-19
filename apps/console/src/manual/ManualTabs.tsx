import { useEffect, useState, type ReactNode } from 'react';
import { AlertTriangle, Inbox, Pencil, X } from 'lucide-react';
import type { BotConnection } from '../store/connectionStore';
import type { AccountOrderObservation, ManualClosedPosition, ManualExitLevel, ManualHolding, ManualOrder, ManualQuote, ManualRiskEvent, ManualSection } from '../types';
import type { getAccountOrderPage, getManualHistory, getManualQuote, getManualRisk } from '../services/api';
import { SOURCE_LABEL, holdingExitPnl, openAccountOrder, managedExits, visibleExits, base, fmt, netPnl, qty, reduceCloses, sizeLabel, wouldFireNow, type EditedLevel, type Side } from './model';
import type { Venue } from '../utils/venue';
import { AccountOrders } from './AccountOrders';
import { AccountOrderHistory } from './AccountOrderHistory';
import { originLabel, originSummary } from './provenance';

export type ManualTab = 'positions' | 'orders' | 'activity' | 'closed' | 'review';

const th = 'px-3 py-1.5 font-semibold';
const sideCls = (side: string) => (side === 'long' || side === 'buy' ? 'text-green-400' : 'text-red-400');

/** What the stops risk now, as one cell reads it. */
export const RiskCell = ({ holding }: { holding: ManualHolding }) => {
    const { amount, pct_capital, pct_equity, coverage } = holding.risk;
    if (amount == null) return <span className="text-gray-600">No SL</span>;
    const partial = coverage < 0.999 ? <span className="text-amber-400"> · SL covers {Math.round(coverage * 100)}%</span> : null;
    if (amount <= 0) return <span><span className="text-green-400">Locked {fmt(-amount)}</span>{partial}</span>;
    const pct = (pct_capital ?? 0) * 100;
    const color = pct >= 2 ? 'text-red-400' : pct >= 1 ? 'text-amber-400' : 'text-gray-300';
    return (
        <span>
            <span className={color}>{fmt(amount)}{pct_capital != null ? ` · ${pct.toFixed(2)}%` : ''}</span>
            {pct_equity != null && <span className="text-gray-600"> / eq {(pct_equity * 100).toFixed(2)}%</span>}
            {partial}
        </span>
    );
};

/** Why the bot holds a level back, as the operator reads it. */
const NOT_SENT: Record<string, string> = {
    below_venue_minimum: 'smaller than the venue will trade',
};

const levelsSummary = (holding: ManualHolding, role: 'tp' | 'sl', digits: number, onCancel?: (holding: ManualHolding, level: ManualExitLevel) => void) => {
    const levels = visibleExits(holding.exits).filter(level => level.role === role);
    if (!levels.length) return '—';
    return levels.map(level => {
        const estimate = holdingExitPnl(holding, level);
        return (
        <span
            key={level.exit_id}
            title={level.source === 'venue' ? 'Account order on the venue. Not attributed to this position or counted as manual SL risk.' : level.refused ? `Not on the venue: ${level.refused}` : level.not_sent ? `Held back: ${NOT_SENT[level.not_sent] ?? level.not_sent}` : undefined}
            className={level.refused || level.not_sent ? 'line-through opacity-60' : undefined}
        >
            {fmt(level.price, digits)}
            <span className="opacity-60">·{role === 'tp' ? (level.kind === 'limit' ? 'L ' : 'M ') : ''}{level.source === 'venue' ? (level.quantity == null ? 'Account full' : qty(level.quantity)) : sizeLabel(level, holding.amount)}</span>{level.source === 'venue' && <span className="text-[10px] text-blue-300"> Venue · account</span>}{onCancel && <button type="button" aria-label={`Cancel ${level.source === 'venue' ? 'venue ' : ''}${role.toUpperCase()} ${fmt(level.price, digits)}`} onClick={event => {event.stopPropagation(); onCancel(holding, level);}} className="ml-1 px-1 text-gray-500 hover:text-red-400">×</button>}{' '}
            <span className="block text-[10px] text-gray-400" title="Gross Manual allocation estimate at this trigger price; excludes fees, funding and slippage. Actual fills and one-way account netting may differ.">
                Est. gross P&amp;L {estimate == null ? 'unavailable' : `${estimate >= 0 ? '+' : ''}${fmt(estimate)} ${holding.settlement_currency ?? ''}`}
            </span>
        </span>
    );});
};

interface Props {
    connection: BotConnection;
    venue: Venue;
    readHistory: typeof getManualHistory;
    readOrders: typeof getAccountOrderPage;
    readQuote: typeof getManualQuote;
    readRisk: typeof getManualRisk;
    section: ManualSection;
    tab: ManualTab;
    onTab: (tab: ManualTab) => void;
    precision: (instrument: string) => number;
    onSelect: (instrument: string) => void;
    /** Each resolves to null when the bot took it, or why it did not -- shown in the dialog. */
    onReduce: (holding: ManualHolding, amount: number) => Promise<string | null>;
    onClose: (holding: ManualHolding) => Promise<string | null>;
    onRelease: (holding: ManualHolding) => Promise<string | null>;
    onSaveLevels: (holding: ManualHolding, levels: EditedLevel[]) => Promise<string | null>;
    onCancelOrder: (order: ManualOrder) => void;
    onCancelExternal?: (order: AccountOrderObservation) => void;
    onCancelExit?: (holding: ManualHolding, level: ManualExitLevel) => void;
    onAdopt: (instrument: string, residual: number) => void;
    /** Book it to the strategy trading the instrument: entered by hand on the strategy's behalf. */
    onAdoptToStrategy: (instrument: string, residual: number) => void;
}

export type { EditedLevel } from './model';

type Modal =
    | { kind: 'detail'; positionId: number; holding?: ManualHolding; closed?: ManualClosedPosition }
    | { kind: 'reduce' | 'close' | 'release'; holding: ManualHolding }
    | { kind: 'levels'; holding: ManualHolding; draft: EditedLevel[] }
    | { kind: 'order'; order: ManualOrder };

export const ManualTabs = (props: Props) => {
    const { connection, section, tab, onTab, precision, onSelect, venue, readHistory, readOrders } = props;
    // A cash account has no leverage and pays no funding; a holding ties up its cost.
    const { cashAccount } = venue;
    const [closed, setClosed] = useState<ManualClosedPosition[]>([]);
    const [modal, setModal] = useState<Modal | null>(null);
    const orders = section.orders ?? [];

    useEffect(() => {
        if (tab !== 'closed') return;
        const controller = new AbortController();
        readHistory(connection, controller.signal).then(setClosed).catch(() => setClosed([]));
        return () => controller.abort();
    }, [connection, tab, readHistory]);

    const tabs: [ManualTab, string, number][] = [
        ['positions', 'Positions', section.holdings.length],
        ['orders', 'Open Orders', orders.length + (section.account_orders ?? []).filter(row => (row.owner === 'manual' || row.owner === 'uncertain' || row.owner === 'venue_system') && openAccountOrder(row) && !orders.some(order => order.client_order_id === row.client_order_id)).length],
        ['activity', 'Order History', 0],
        ['closed', 'Position History', closed.length],
        ['review', 'Needs Review', section.residuals.length],
    ];

    let body: ReactNode;
    if (tab === 'positions') {
        body = (
            <table className="w-full text-left text-xs text-gray-400">
                <thead className="text-[11px] uppercase text-gray-500 sticky top-0 z-10 bg-surface-elevated border-b border-border-subtle">
                    <tr>{['Pair', 'Side', ...(cashAccount ? [] : ['Lev']), 'Avg Price', 'Mark', 'Amount', cashAccount ? 'Cost' : 'Margin', 'PnL (net)', 'TP / SL', 'SL Risk (now)', 'Source', 'Entry Time', ''].map(h => <th key={h} className={th}>{h}</th>)}</tr>
                </thead>
                <tbody>
                    {section.holdings.length ? section.holdings.map(h => {
                        const digits = precision(h.instrument_id);
                        const margin = (h.average_price * h.amount) / Math.max(h.leverage, 1);
                        const net = netPnl(h);
                        return (
                            <tr key={h.instrument_id} onClick={() => onSelect(h.instrument_id)} className="border-b border-border-subtle table-row-hover cursor-pointer">
                                <td className={`px-3 py-1.5 font-semibold ${(net ?? 0) >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                                    <div className="flex items-center gap-1.5">
                                        {h.instrument_id}
                                        {Math.abs(h.strategies) > 1e-12 && <span className="text-[10px] font-normal px-1 py-0.5 rounded bg-blue-500/10 text-blue-300 border border-blue-500/20" title="A strategy holds this symbol too">+ strategy</span>}
                                    </div>
                                    <div className="font-mono text-[10px] text-gray-600 font-normal">#{h.position_id}</div>
                                </td>
                                <td className={`px-3 py-1.5 font-semibold ${sideCls(h.side)}`}>{h.side.toUpperCase()}</td>
                                {!cashAccount && <td className="px-3 py-1.5 font-mono text-gray-500">{h.leverage}x</td>}
                                <td className="px-3 py-1.5 font-mono">{fmt(h.average_price, digits)}</td>
                                <td className="px-3 py-1.5 font-mono">{fmt(h.mark_price, digits)}</td>
                                <td className="px-3 py-1.5 font-mono">{qty(h.amount)}</td>
                                <td className="px-3 py-1.5 font-mono">{fmt(margin)}</td>
                                <td className={`px-3 py-1.5 font-mono ${(net ?? 0) >= 0 ? 'text-green-400' : 'text-red-400'}`} title={cashAccount ? 'Unrealized PnL less fees paid' : 'Unrealized PnL less fees and funding paid'}>
                                    {net == null ? '—' : `${net >= 0 ? '+' : ''}${fmt(net)}`}
                                    {net != null && margin > 0 && <span className="opacity-60"> ({((net / margin) * 100).toFixed(2)}%)</span>}
                                </td>
                                <td className="px-3 py-1.5 font-mono whitespace-nowrap">
                                    <span className="text-green-400">{levelsSummary(h, 'tp', digits, props.onCancelExit)}</span> / <span className="text-red-400">{levelsSummary(h, 'sl', digits, props.onCancelExit)}</span>
                                    {h.plain_exits && <span className="ml-1 text-[10px] px-1 py-0.5 rounded bg-amber-500/10 text-amber-300 border border-amber-500/25" title="A strategy holds the other side, so these go out as plain stop/limit orders sized to your amount">plain, not reduce-only</span>}
                                    <button type="button" aria-label="Edit TP / SL" onClick={event => { event.stopPropagation(); setModal({ kind: 'levels', holding: h, draft: managedExits(h.exits).map(level => ({ exit_id: level.exit_id, role: level.role, kind: level.kind, price: String(level.price), full: level.quantity == null, pct: level.quantity == null ? '100' : String(Math.round((level.quantity / h.amount) * 100)) })) }); }} className="ml-1 text-gray-500 hover:text-blue-400">
                                        <Pencil className="w-3 h-3 inline" />
                                    </button>
                                </td>
                                <td className="px-3 py-1.5 font-mono whitespace-nowrap">
                                    <RiskCell holding={h} />{' '}
                                    <button type="button" onClick={event => { event.stopPropagation(); setModal({ kind: 'detail', positionId: h.position_id, holding: h }); }} className="ml-1 text-[10px] text-blue-400 hover:text-blue-300">details</button>
                                </td>
                                <td className="px-3 py-1.5 text-gray-500">{originSummary(h.origins)}</td>
                                <td className="px-3 py-1.5 whitespace-nowrap">{new Date(h.opened_at).toLocaleString()}</td>
                                <td className="px-3 py-1.5 whitespace-nowrap">
                                    <div className="flex gap-1">
                                        <button type="button" onClick={event => { event.stopPropagation(); setModal({ kind: 'reduce', holding: h }); }} className="text-[10px] px-1.5 py-0.5 rounded text-gray-400 hover:text-white hover:bg-surface-overlay">Reduce</button>
                                        <button type="button" onClick={event => { event.stopPropagation(); setModal({ kind: 'close', holding: h }); }} className="text-[10px] px-1.5 py-0.5 rounded text-red-400 hover:bg-red-500/10">Close</button>
                                        <button type="button" onClick={event => { event.stopPropagation(); setModal({ kind: 'release', holding: h }); }} className="text-[10px] px-1.5 py-0.5 rounded text-gray-600 hover:text-gray-300" title="Forget the record without sending an order">Release</button>
                                    </div>
                                </td>
                            </tr>
                        );
                    }) : (
                        <tr><td colSpan={13} className="px-4 py-10 text-center"><Inbox className="w-8 h-8 text-gray-700 mx-auto mb-2" aria-hidden /><span className="text-gray-600 text-sm">No manual positions</span></td></tr>
                    )}
                </tbody>
            </table>
        );
    } else if (tab === 'orders') {
        body = (
            <>
            <table className="w-full text-left text-xs text-gray-400">
                <thead className="text-[11px] uppercase text-gray-500 sticky top-0 bg-surface-elevated border-b border-border-subtle">
                    <tr>{['Pair', 'Side', 'Type', 'Price', 'Amount', 'Filled', 'Status', 'TP / SL', 'Placed', ''].map(h => <th key={h} className={th}>{h}</th>)}</tr>
                </thead>
                <tbody>
                    {orders.length ? orders.map(order => (
                        <tr key={order.client_order_id} onClick={() => setModal({ kind: 'order', order })} className="border-b border-border-subtle table-row-hover cursor-pointer">
                            <td className="px-3 py-1.5 text-gray-200">{order.instrument_id}<div className="text-[10px] text-blue-300">{originLabel(order.origin)}</div></td>
                            <td className={`px-3 py-1.5 font-semibold ${sideCls(order.side)}`}>{order.side.toUpperCase()}</td>
                            <td className="px-3 py-1.5">{order.order_type}</td>
                            <td className="px-3 py-1.5 font-mono">{order.price == null ? 'market' : fmt(order.price, precision(order.instrument_id))}</td>
                            <td className="px-3 py-1.5 font-mono">{qty(order.amount)}</td>
                            <td className="px-3 py-1.5 font-mono">{qty(order.filled)}</td>
                            <td className="px-3 py-1.5">{order.status.replaceAll('_', ' ').toLowerCase()}</td>
                            <td className="px-3 py-1.5 font-mono whitespace-nowrap">
                                {order.exits.length ? order.exits.map((level, i) => (
                                    <span key={i} className={level.role === 'tp' ? 'text-green-400' : 'text-red-400'}>{level.role.toUpperCase()} {level.price} {level.fraction == null ? 'Full' : `${Math.round(level.fraction * 100)}%`} </span>
                                )) : '—'}
                            </td>
                            <td className="px-3 py-1.5 whitespace-nowrap">{new Date(order.created_at).toLocaleString()}</td>
                            <td className="px-3 py-1.5"><button type="button" aria-label={`Cancel selected ${order.order_type} ${order.instrument_id}`} onClick={event => { event.stopPropagation(); props.onCancelOrder(order); }} className="text-red-400 hover:text-red-300">×</button></td>
                        </tr>
                    )) : <tr><td colSpan={10} className="px-4 py-10 text-center text-gray-600 text-sm">No open manual orders</td></tr>}
                </tbody>
            </table>
            <AccountOrders orders={section.account_orders ?? []} errors={section.external_tracking_errors ?? {}} onCancel={props.onCancelExternal} excludeClientIds={orders.map(order => order.client_order_id)} truncated={section.account_order_history_truncated} />
            </>
        );
    } else if (tab === 'activity') {
        body = <AccountOrderHistory readPage={readOrders} key={connection.id} connection={connection} latest={section.account_orders ?? []} />;
    } else if (tab === 'closed') {
        body = (
            <table className="w-full text-left text-xs text-gray-400">
                <thead className="text-[11px] uppercase text-gray-500 sticky top-0 bg-surface-elevated border-b border-border-subtle">
                    <tr>{['Position', 'Pair', 'Side', 'Source', 'Opened', 'Closed', 'How it closed', 'Max SL Risk', 'Events', ''].map(h => <th key={h} className={th}>{h}</th>)}</tr>
                </thead>
                <tbody>
                    {closed.length ? closed.map(row => (
                        <tr key={row.position_id} onClick={() => setModal({ kind: 'detail', positionId: row.position_id, closed: row })} className="border-b border-border-subtle table-row-hover cursor-pointer">
                            <td className="px-3 py-1.5 font-mono">#{row.position_id}</td>
                            <td className="px-3 py-1.5 text-gray-200">{row.instrument_id}</td>
                            <td className={`px-3 py-1.5 font-semibold ${sideCls(row.side)}`}>{row.side.toUpperCase()}</td>
                            <td className="px-3 py-1.5 text-blue-300">{originSummary(row.origins)}</td>
                            <td className="px-3 py-1.5 font-mono">{new Date(row.opened_at).toLocaleString()}</td>
                            <td className="px-3 py-1.5 font-mono">{new Date(row.closed_at).toLocaleString()}</td>
                            <td className="px-3 py-1.5">{SOURCE_LABEL[row.closed_by] ?? row.closed_by}</td>
                            <td className="px-3 py-1.5 font-mono text-amber-300">{row.max_risk_pct_capital == null ? '—' : `${(row.max_risk_pct_capital * 100).toFixed(2)}%`}</td>
                            <td className="px-3 py-1.5 font-mono">{row.events}</td>
                            <td className="px-3 py-1.5 text-[10px] text-blue-400">details</td>
                        </tr>
                    )) : <tr><td colSpan={9} className="px-4 py-10 text-center text-gray-600 text-sm">No closed manual positions</td></tr>}
                </tbody>
            </table>
        );
    } else {
        body = section.residuals.length ? section.residuals.map(residual => (
            <div key={residual.instrument_id} className="m-3 flex items-center justify-between gap-3 flex-wrap rounded-lg border border-amber-500/25 bg-amber-500/5 px-4 py-3">
                <div>
                    <div className="text-sm text-amber-400 font-semibold flex items-center gap-1.5">
                        <AlertTriangle className="w-4 h-4" aria-hidden />{residual.instrument_id} {residual.residual > 0 ? '+' : ''}{qty(residual.residual)}
                        {residual.entries_held && <span className="text-[11px] font-semibold uppercase tracking-wider text-amber-400 ml-1">Entries held</span>}
                    </div>
                    <div className="text-xs text-amber-200/70 mt-0.5 font-mono">
                        venue {qty(residual.venue)} = strategies {qty(residual.strategies)} + manual {qty(residual.manual)} + unexplained {qty(residual.residual)}
                    </div>
                    <div className="text-xs text-gray-400 mt-1 max-w-[70ch] leading-relaxed">
                        The account's order history does not explain this. Orders from the exchange app become manual positions on their own, so only differences with no known source land here — a liquidation, for one.{residual.entries_held ? ' New strategy entries on this symbol are held until it is resolved.' : ''}
                    </div>
                </div>
                <div className="flex gap-2 flex-wrap">
                    <button type="button" onClick={() => props.onAdopt(residual.instrument_id, residual.residual)} className="px-3 py-1.5 text-xs bg-violet-500/15 text-violet-300 border border-violet-500/30 hover:bg-violet-500/25 rounded-lg">
                        It was mine → manual position
                    </button>
                    <button type="button" onClick={() => props.onAdoptToStrategy(residual.instrument_id, residual.residual)} className="px-3 py-1.5 text-xs bg-blue-500/15 text-blue-300 border border-blue-500/30 hover:bg-blue-500/25 rounded-lg">
                        Entered for the strategy → strategy position
                    </button>
                </div>
            </div>
        )) : <div className="px-4 py-10 text-center text-gray-600 text-sm">Nothing to review</div>;
    }

    return (
        <div className="h-[34%] min-h-[220px] shrink-0 flex flex-col bg-surface">
            <div className="flex gap-1 px-2 pt-2 border-b border-border-subtle overflow-x-auto" role="tablist">
                {tabs.map(([key, label, count]) => (
                    <button key={key} type="button" role="tab" aria-selected={tab === key} onClick={() => onTab(key)} className={`px-4 py-2.5 text-sm font-medium rounded-t-lg transition-all whitespace-nowrap ${tab === key ? 'bg-surface-elevated text-white border border-border-subtle border-b-transparent -mb-px' : 'text-gray-500 hover:text-gray-300 hover:bg-surface-elevated/50'}`}>
                        {label}
                        {count > 0 && <span className={`ml-2 px-1.5 py-0.5 rounded-full text-[10px] font-semibold ${key === 'review' ? 'bg-amber-500/20 text-amber-400' : 'bg-blue-500/20 text-blue-400'}`}>{count}</span>}
                    </button>
                ))}
            </div>
            <div className="flex-1 min-h-0 overflow-auto">{body}</div>
            {tab === 'positions' && <p className="border-t border-border-subtle px-3 py-1 text-[10px] text-gray-500">TP estimates are gross Manual allocation P&amp;L, excluding fees, funding and slippage. Execution is not guaranteed. One-way positions net across owners; actual account fills may differ. Inverse or unknown contracts: estimate unavailable.</p>}
            {modal && <ManualModal modal={modal} setModal={setModal} {...props} />}
        </div>
    );
};

const Frame = ({ title, wide, onClose, children, footer }: { title: ReactNode; wide?: boolean; onClose: () => void; children: ReactNode; footer?: ReactNode }) => (
    <div className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4" onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
        <div role="dialog" aria-label={typeof title === 'string' ? title : undefined} className={`bg-surface border border-border-subtle rounded-2xl shadow-card-hover w-full ${wide ? 'max-w-4xl max-h-[90vh] flex flex-col' : 'max-w-md'}`}>
            <div className="flex justify-between items-center p-5 border-b border-border-subtle">
                <h2 className="text-lg font-bold text-white flex items-center gap-2 flex-wrap">{title}</h2>
                <button type="button" aria-label="Close dialog" onClick={onClose} className="text-gray-500 hover:text-white p-1.5 rounded-lg hover:bg-surface-elevated"><X className="w-5 h-5" /></button>
            </div>
            <div className={`p-5 space-y-3 ${wide ? 'overflow-y-auto' : ''}`}>{children}</div>
            {footer && <div className="p-4 border-t border-border-subtle flex justify-end gap-2">{footer}</div>}
        </div>
    </div>
);

const RiskEvents = ({ events, digits }: { events: ManualRiskEvent[]; digits: number }) => (
    <table className="w-full text-left text-xs text-gray-400">
        <thead className="text-[11px] uppercase text-gray-500 bg-surface-elevated border-b border-border-subtle">
            <tr>{['Time', 'Event', 'Cause', 'Amount', 'Avg Price', 'SL', 'Mark', 'Capital / Equity', 'SL Risk'].map(h => <th key={h} className={th}>{h}</th>)}</tr>
        </thead>
        <tbody>
            {[...events].reverse().map(event => {
                const equity = event.capital != null && event.unrealized_pnl != null ? event.capital + event.unrealized_pnl : null;
                return (
                    <tr key={event.id} className="border-b border-border-subtle">
                        <td className="px-3 py-1.5 font-mono whitespace-nowrap">{new Date(event.at).toLocaleString()}</td>
                        <td className="px-3 py-1.5 text-gray-200 whitespace-nowrap">{event.kind.replaceAll('_', ' ')}</td>
                        <td className="px-3 py-1.5">{SOURCE_LABEL[event.cause] ?? event.cause}</td>
                        <td className="px-3 py-1.5 font-mono">{qty(event.quantity)}</td>
                        <td className="px-3 py-1.5 font-mono">{fmt(event.average_price, digits)}</td>
                        <td className="px-3 py-1.5 font-mono whitespace-nowrap">{event.stops.length ? event.stops.map(stop => `${fmt(stop.price, digits)}×${qty(stop.quantity)}`).join(' ') : '—'}</td>
                        <td className="px-3 py-1.5 font-mono">{fmt(event.mark_price, digits)}</td>
                        <td className="px-3 py-1.5 font-mono whitespace-nowrap">{fmt(event.capital)} / {fmt(equity)}</td>
                        <td className="px-3 py-1.5 font-mono whitespace-nowrap">
                            {event.quantity === 0 ? <span className="text-gray-600">Closed · 0</span>
                                : event.risk == null ? <span className="text-gray-600">No SL</span>
                                    : event.risk <= 0 ? <span className="text-green-400">Locked {fmt(-event.risk)}</span>
                                        : <span className="text-amber-300">{fmt(event.risk)}{event.risk_pct_capital != null ? ` · ${(event.risk_pct_capital * 100).toFixed(2)}%` : ''}{event.coverage != null && event.coverage < 0.999 ? ` · covers ${Math.round(event.coverage * 100)}%` : ''}</span>}
                        </td>
                    </tr>
                );
            })}
        </tbody>
    </table>
);

const ManualModal = ({ modal, setModal, connection, venue, readQuote, readRisk, section, precision, onReduce, onClose, onRelease, onSaveLevels, onCancelExit }: Props & { modal: Modal; setModal: (modal: Modal | null) => void }) => {
    const { unit, cashAccount } = venue;
    const [events, setEvents] = useState<ManualRiskEvent[]>([]);
    const [amount, setAmount] = useState('');
    const [draft, setDraft] = useState<EditedLevel[]>(modal.kind === 'levels' ? modal.draft : []);
    const [problem, setProblem] = useState<string | null>(null);
    const [busy, setBusy] = useState(false);
    // A reduce needs the venue's minimums to say when it closes everything.
    const [minimums, setMinimums] = useState<ManualQuote | null>(null);
    const reducing = modal.kind === 'reduce' ? modal.holding.instrument_id : null;
    useEffect(() => {
        if (!reducing) return;
        const controller = new AbortController();
        readQuote(connection, reducing, controller.signal).then(setMinimums).catch(() => setMinimums(null));
        return () => controller.abort();
    }, [connection, reducing, readQuote]);
    const close = () => setModal(null);
    // The holding as the bot holds it now, not as it was when the dialog opened.
    const current = (held: ManualHolding) => section.holdings.find(item => item.instrument_id === held.instrument_id) ?? held;
    const submit = async (send: () => Promise<string | null>) => {
        if (busy) return;
        setBusy(true);
        setProblem(null);
        const failure = await send();
        setBusy(false);
        if (failure === null) close();
        else setProblem(failure);
    };
    const positionId = modal.kind === 'detail' ? modal.positionId : null;

    useEffect(() => {
        if (positionId == null) return;
        const controller = new AbortController();
        readRisk(connection, positionId, controller.signal).then(setEvents).catch(() => setEvents([]));
        return () => controller.abort();
    }, [connection, positionId, readRisk]);

    const cell = (label: string, value: ReactNode) => (
        <div className="bg-surface-elevated rounded-lg px-3 py-2"><div className="text-[11px] text-gray-500">{label}</div><div className="font-mono text-sm text-white">{value}</div></div>
    );

    if (modal.kind === 'detail') {
        const h = modal.holding;
        const row = modal.closed;
        const instrument = h?.instrument_id ?? row?.instrument_id ?? events[0]?.symbol ?? '';
        const digits = precision(instrument);
        return (
            <Frame wide onClose={close} title={<>{instrument} <span className={sideCls(h?.side ?? row?.side ?? '')}>{(h?.side ?? row?.side ?? '').toUpperCase()}</span> <span className="font-mono text-xs text-gray-500">#{modal.positionId}</span> <span className={`text-[11px] px-1.5 py-0.5 rounded ${h ? 'bg-blue-500/15 text-blue-300' : 'bg-surface-overlay text-gray-400'}`}>{h ? 'open' : 'closed'}</span></>}>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                    {h ? <>
                        {cell('Amount', qty(h.amount))}
                        {cell('Avg price', fmt(h.average_price, digits))}
                        {!cashAccount && cell('Leverage', `${h.leverage}x`)}
                        {cell('Mark', fmt(h.mark_price, digits))}
                        {cell('Take profit', levelsSummary(h, 'tp', digits, onCancelExit))}
                        {cell('Source', originSummary(h.origins))}
                        {cell('Stop loss', levelsSummary(h, 'sl', digits, onCancelExit))}
                        {cell(cashAccount ? 'PnL (net of fees)' : 'PnL (net of fees, funding)', fmt(netPnl(h)))}
                        {cell('SL risk now', <RiskCell holding={h} />)}
                    </> : row ? <>
                        {cell('Source', originSummary(row.origins))}
                        {cell('Realized PnL (before fees)', fmt(row.realized_pnl))}
                        {cell('Fees', row.fees == null ? 'Unconfirmed' : fmt(row.fees))}
                        {cell('Opened', new Date(row.opened_at).toLocaleString())}
                        {cell('Closed', new Date(row.closed_at).toLocaleString())}
                        {cell('How it closed', SOURCE_LABEL[row.closed_by] ?? row.closed_by)}
                        {cell('Max SL risk', row.max_risk_pct_capital == null ? '—' : `${(row.max_risk_pct_capital * 100).toFixed(2)}%`)}
                    </> : null}
                </div>
                {row?.fills && <section aria-label="Position executions" className="text-xs text-gray-400 space-y-2">
                    <h3 className="font-semibold text-gray-300">Executions</h3>
                    {row.fills.map((fill,index)=><div key={index} className="flex gap-3 flex-wrap border-b border-border-subtle pb-1"><span className="text-blue-300">{originLabel(fill.provenance?.origin)}</span><span>{fill.position_effect} · {qty(fill.amount)} @ {fmt(fill.avg_price,digits)}</span><span>{new Date(fill.timestamp).toLocaleString()}</span></div>)}
                </section>}
                <div>
                    <h3 className="text-xs font-semibold text-gray-400 uppercase tracking-wider mb-2">Events &amp; SL risk</h3>
                    <div className="rounded-lg border border-border-subtle overflow-x-auto">
                        {events.length ? <RiskEvents events={events} digits={digits} /> : <div className="px-3 py-4 text-xs text-gray-600">No events recorded</div>}
                    </div>
                    {h && <div className="text-[11px] text-gray-600 mt-2">SL risk now uses the account as it is; each event row keeps the account at that moment.{h.plain_exits ? ` Strategies hold the other side of ${base(h.instrument_id)}, so the take profit and stop loss are plain orders for ${qty(h.amount)} (not reduce-only). When one fills the bot cancels the other; if the bot is offline at that moment, the one left can open a new position. Both rest reduce-only once the strategies go flat or turn ${h.side}.` : ''}</div>}
                </div>
            </Frame>
        );
    }
    if (modal.kind === 'order') {
        const order = modal.order;
        return (
            <Frame onClose={close} title={<>{order.instrument_id} <span className={sideCls(order.side)}>{order.side.toUpperCase()}</span> <span className="text-[11px] px-1.5 py-0.5 rounded bg-blue-500/15 text-blue-300">{order.order_type} · {order.status.toLowerCase()}</span></>}>
                <div className="grid grid-cols-2 gap-2">
                    {cell('Price', order.price == null ? 'market' : fmt(order.price, precision(order.instrument_id)))}
                    {cell('Amount', qty(order.amount))}
                    {cell('Filled', qty(order.filled))}
                    {cell('Original source', originLabel(order.origin))}
                    {cell('Placed', new Date(order.created_at).toLocaleString())}
                </div>
                <div className="text-xs text-gray-500">Its TP/SL rest once it fills; the risk history starts when it becomes a position.</div>
            </Frame>
        );
    }
    const h = current(modal.holding);
    if (modal.kind === 'levels') {
        const side = h.side as Side;
        const save = async () => {
            for (const level of draft) {
                const price = Number(level.price);
                if (!price) continue;
                if (wouldFireNow(side, level.role, h.mark_price, price)) {
                    setProblem(`${level.role === 'tp' ? 'Take profit' : 'Stop loss'} ${price} would fire at once against the mark ${h.mark_price}`);
                    return;
                }
            }
            for (const role of ['tp', 'sl'] as const) {
                const share = draft.filter(level => level.role === role && !level.full && Number(level.price)).reduce((sum, level) => sum + (Number(level.pct) || 0), 0);
                if (share > 100) { setProblem(`${role.toUpperCase()} sizes add up to ${share}%`); return; }
            }
            await submit(() => onSaveLevels(h, draft));
        };
        return (
            <Frame
                onClose={close}
                title={`${h.instrument_id} · Edit TP / SL levels`}
                footer={<><button type="button" onClick={close} className="px-4 py-2 text-sm text-gray-500 hover:text-white rounded-lg">Cancel</button><button type="button" disabled={busy} onClick={() => { void save(); }} className="px-4 py-2 text-sm bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white rounded-lg">{busy ? 'Saving…' : 'Save levels'}</button></>}
            >
                {(['tp', 'sl'] as const).map(role => {
                    const rows = draft.map((level, index) => ({ level, index })).filter(row => row.level.role === role);
                    const color = role === 'tp' ? 'text-green-400' : 'text-red-400';
                    return (
                        <div key={role} className="space-y-1.5">
                            <div className="flex justify-between text-xs"><span className={`font-medium ${color}`}>{role === 'tp' ? 'Take profit' : 'Stop loss'}</span>{role === 'sl' && <span className="text-gray-600">Stop market</span>}</div>
                            {rows.map(({ level, index }, n) => {
                                const locks = role === 'sl' && Number(level.price) && (side === 'long' ? Number(level.price) >= h.average_price : Number(level.price) <= h.average_price);
                                return (
                                    <div key={index} className="flex items-center gap-2">
                                        {rows.length > 1 && <span className={`w-4 text-[11px] font-mono ${color} opacity-70`}>{n + 1}</span>}
                                        <input aria-label={`${role} level ${n + 1} price`} value={level.price} onChange={event => setDraft(draft.map((item, i) => i === index ? { ...item, price: event.target.value } : item))} className="flex-1 min-w-0 bg-surface-elevated border border-border-subtle rounded-lg px-3 py-1.5 text-white text-sm font-mono" />
                                        {role === 'tp' && (
                                            <div className="flex bg-gray-800 rounded-md p-0.5 shrink-0">
                                                {(['limit', 'market'] as const).map(kind => <button key={kind} type="button" onClick={() => setDraft(draft.map((item, i) => i === index ? { ...item, kind } : item))} className={`px-2 py-0.5 rounded text-[11px] ${level.kind === kind ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>{kind === 'limit' ? 'Limit' : 'Market'}</button>)}
                                            </div>
                                        )}
                                        <div className="flex bg-gray-800 rounded-md p-0.5 shrink-0">
                                            <button type="button" onClick={() => setDraft(draft.map((item, i) => i === index ? { ...item, full: true } : item))} className={`px-2 py-0.5 rounded text-[11px] ${level.full ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>Full</button>
                                            <button type="button" onClick={() => setDraft(draft.map((item, i) => i === index ? { ...item, full: false, pct: Number(item.pct) && Number(item.pct) < 100 ? item.pct : '50' } : item))} className={`px-2 py-0.5 rounded text-[11px] ${!level.full ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>%</button>
                                        </div>
                                        {!level.full && <input aria-label={`${role} level ${n + 1} share`} value={level.pct} onChange={event => setDraft(draft.map((item, i) => i === index ? { ...item, pct: event.target.value } : item))} className="w-14 bg-surface-elevated border border-border-subtle rounded-lg px-2 py-1.5 text-white text-sm font-mono text-right" />}
                                        {locks ? <span className="text-[10px] text-green-400">locks profit</span> : null}
                                        <button type="button" aria-label="Remove level" onClick={() => setDraft(draft.filter((_, i) => i !== index))} className="text-gray-600 hover:text-red-400"><X className="w-4 h-4" /></button>
                                    </div>
                                );
                            })}
                            <button type="button" onClick={() => setDraft([...draft, { role, kind: role === 'tp' ? 'limit' : 'market', price: '', full: rows.length === 0, pct: rows.length ? '50' : '100' }])} className="text-xs text-blue-400">+ {rows.length ? 'Split into another level' : role === 'tp' ? 'Add take profit' : 'Add stop loss'}</button>
                        </div>
                    );
                })}
                <p className="text-xs text-gray-500">Full always covers the whole position ({qty(h.amount)} {base(h.instrument_id)} now). A % is fixed at its share when you save. Moving the stop loss past the entry keeps it a stop loss and shows the profit it locks. Each stop loss change is recorded with the account at that moment. Triggers on the venue's last price.</p>
                {problem && <div role="alert" className="text-[11px] text-red-400">{problem}</div>}
            </Frame>
        );
    }
    const reduceAmount = Number(amount);
    const closesAll = modal.kind === 'reduce' && reduceAmount > 0
        && reduceCloses(reduceAmount, h.amount, minimums?.price ?? h.mark_price ?? null, minimums?.min_quantity, minimums?.min_notional);
    const titles = { reduce: closesAll ? 'Close all' : 'Reduce', close: 'Close at market', release: 'Release manual record' } as const;
    const confirm = async () => {
        if (modal.kind === 'reduce') {
            const value = Number(amount);
            if (!(value > 0)) return;
            await submit(() => onReduce(h, value));
        } else if (modal.kind === 'close') await submit(() => onClose(h));
        else await submit(() => onRelease(h));
    };
    return (
        <Frame
            onClose={close}
            title={`${h.instrument_id} · ${titles[modal.kind]}`}
            footer={<><button type="button" onClick={close} className="px-4 py-2 text-sm text-gray-500 hover:text-white rounded-lg">Cancel</button><button type="button" disabled={busy} onClick={() => { void confirm(); }} className="px-4 py-2 text-sm bg-red-600 hover:bg-red-500 disabled:opacity-50 text-white rounded-lg">{busy ? 'Sending…' : titles[modal.kind]}</button></>}
        >
            {modal.kind === 'reduce' && (
                <label className="block"><span className="block text-xs text-gray-500 mb-1.5 font-medium">Amount</span>
                    <input aria-label="Reduce amount" value={amount} onChange={event => setAmount(event.target.value)} placeholder={`max ${qty(h.amount)}`} className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm font-mono" />
                    {closesAll && reduceAmount < h.amount && (
                        <span role="note" className="block mt-1.5 text-[11px] text-amber-300">
                            {qty(h.amount - reduceAmount)} {base(h.instrument_id)} would be left, too small to close on its own
                            {minimums?.min_notional != null ? ` (venue minimum ${minimums.min_notional}${unit ? ` ${unit}` : ''}, kept with 10% room)` : ''}, so this closes the whole {qty(h.amount)}.
                        </span>
                    )}
                </label>
            )}
            {modal.kind === 'close' && <p className="text-sm text-gray-400">Closes the manual {h.side.toUpperCase()} {qty(h.amount)} only. Strategy positions on {base(h.instrument_id)} stay as they are, and its TP/SL are cancelled.</p>}
            {modal.kind === 'release' && <p className="text-sm text-gray-400">Deletes the record without sending an order. If the venue still holds the amount, it shows up again under Needs Review and strategy entries on {base(h.instrument_id)} are held.</p>}
            {problem && <div role="alert" className="text-[11px] text-red-400">{problem}</div>}
        </Frame>
    );
};
