import { Lock, X } from 'lucide-react';
import type { EntryBlock, ManualQuote } from '../types';
import {
    base,
    estimatedLiquidation,
    figures,
    fmt,
    levelsForOrder,
    newLevel,
    qty,
    refusal,
    stopRisk,
    type DraftLevel,
    type Side,
    type TicketState,
} from './model';
import { CommandFailure } from '../components/CommandFailure';
import { useVenue } from '../hooks/useVenue';

const LEVERAGES = [1, 2, 3, 5, 10, 20];
const inputCls = 'flex-1 min-w-0 bg-transparent py-2 text-xs text-white text-right font-mono focus:outline-none';
const sideCls = (side: Side) => (side === 'long' ? 'text-green-400' : 'text-red-400');

interface Props {
    instrument: string;
    ticket: TicketState;
    onChange: (next: TicketState) => void;
    quote: ManualQuote | null;
    available: number | null;
    wallet: number | null;
    equity: number | null;
    marginPolicy: string | null;
    blocks: EntryBlock[];
    onPlace: (side: Side) => void;
    sending: boolean;
    failure: string | null;
}

/** The operator's own order: not owned by any strategy, confirmed before it goes. */
export const OrderTicket = ({ instrument, ticket, onChange, quote, available, wallet, equity, marginPolicy, blocks, onPlace, sending, failure }: Props) => {
    // A cash account has no margin mode, leverage or short side, and buys at cost.
    const venue = useVenue();
    const { unit, cashAccount } = venue;
    const last = quote?.price ?? null;
    const now = figures(ticket, last, available);
    const set = (patch: Partial<TicketState>) => onChange({ ...ticket, ...patch, side: patch.side ?? null });
    const setLevel = (index: number, patch: Partial<DraftLevel>) =>
        onChange({ ...ticket, side: null, levels: ticket.levels.map((level, i) => (i === index ? { ...level, ...patch } : level)) });
    const fixed = quote?.leverage_fixed_by ?? null;
    const fixedLeverage = fixed ? quote?.leverage ?? null : null;
    const refusedLong = refusal('long', ticket, now, quote, available, blocks, instrument, venue);
    const refusedShort = refusal('short', ticket, now, quote, available, blocks, instrument, venue);
    const strategyNet = quote?.strategy_net ?? 0;
    const strategySide: Side | null = Math.abs(strategyNet) > 1e-12 ? (strategyNet > 0 ? 'long' : 'short') : null;
    const guessSide = (): Side | null => {
        const stop = Number(ticket.levels.find(level => level.role === 'sl')?.price);
        const target = Number(ticket.levels.find(level => level.role === 'tp')?.price);
        if (stop) return stop < now.price ? 'long' : 'short';
        if (target) return target > now.price ? 'long' : 'short';
        return null;
    };
    const previewSide = ticket.side ?? guessSide();
    const preview = ticket.tpsl && previewSide && now.quantity > 0
        ? stopRisk(previewSide, now.price, now.quantity, ticket.levels
            .filter(level => level.role === 'sl' && Number(level.price) > 0)
            .map(level => ({ price: Number(level.price), full: level.full, quantity: (now.quantity * (Number(level.pct) || 0)) / 100 })))
        : null;
    const liquidation = previewSide && !cashAccount ? estimatedLiquidation(previewSide, now.price, now.quantity, now.margin, available) : null;
    const afterMargin = available != null ? available - now.margin : null;

    const levelRows = (role: 'tp' | 'sl') => {
        const rows = ticket.levels.map((level, index) => ({ level, index })).filter(row => row.level.role === role);
        const share = rows.filter(row => !row.level.full).reduce((sum, row) => sum + (Number(row.level.pct) || 0), 0);
        const color = role === 'tp' ? 'text-green-400' : 'text-red-400';
        return (
            <div className="space-y-1.5">
                <div className="flex items-center justify-between">
                    <span className={`text-[11px] font-medium ${color}`}>{role === 'tp' ? 'Take profit' : 'Stop loss'}</span>
                    {role === 'sl' && <span className="text-[10px] text-gray-600">Stop market</span>}
                </div>
                {rows.map(({ level, index }, n) => (
                    <div key={index} className="flex items-center gap-1.5">
                        {rows.length > 1 && <span className={`w-4 text-[10px] font-mono ${color} opacity-70`}>{n + 1}</span>}
                        <input
                            aria-label={`${role} price ${n + 1}`}
                            value={level.price}
                            onChange={event => setLevel(index, { price: event.target.value })}
                            placeholder={role === 'tp' ? 'TP price' : 'SL trigger'}
                            inputMode="decimal"
                            className="flex-1 min-w-0 bg-surface-overlay border border-border-subtle rounded-lg px-2 py-1.5 text-xs text-white text-right font-mono focus:outline-none focus:border-blue-500/50"
                        />
                        {role === 'tp' && (
                            <div className="flex bg-gray-800 rounded-md p-0.5 shrink-0">
                                {(['limit', 'market'] as const).map(kind => (
                                    <button key={kind} type="button" onClick={() => setLevel(index, { kind })} className={`px-1.5 py-0.5 rounded text-[10px] ${level.kind === kind ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>
                                        {kind === 'limit' ? 'Limit' : 'Market'}
                                    </button>
                                ))}
                            </div>
                        )}
                        <div className="flex bg-gray-800 rounded-md p-0.5 shrink-0">
                            <button type="button" onClick={() => setLevel(index, { full: true })} className={`px-1.5 py-0.5 rounded text-[10px] ${level.full ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>Full</button>
                            <button type="button" onClick={() => setLevel(index, { full: false, pct: Number(level.pct) && Number(level.pct) < 100 ? level.pct : '50' })} className={`px-1.5 py-0.5 rounded text-[10px] ${!level.full ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>%</button>
                        </div>
                        {!level.full && (
                            <input
                                aria-label={`${role} share ${n + 1}`}
                                value={level.pct}
                                onChange={event => setLevel(index, { pct: event.target.value })}
                                inputMode="decimal"
                                className="w-10 bg-surface-overlay border border-border-subtle rounded-lg px-1 py-1.5 text-xs text-white text-right font-mono focus:outline-none focus:border-blue-500/50"
                            />
                        )}
                        <button type="button" aria-label="Remove level" onClick={() => onChange({ ...ticket, side: null, levels: ticket.levels.filter((_, i) => i !== index) })} className="text-gray-600 hover:text-red-400">
                            <X className="w-3 h-3" />
                        </button>
                    </div>
                ))}
                <button
                    type="button"
                    onClick={() => {
                        const levels = [...ticket.levels];
                        const same = levels.filter(level => level.role === role);
                        if (same.length === 1 && same[0].full) {
                            const at = levels.indexOf(same[0]);
                            levels[at] = { ...same[0], full: false, pct: '50' };
                        }
                        const used = levels.filter(level => level.role === role && !level.full).reduce((sum, level) => sum + (Number(level.pct) || 0), 0);
                        levels.push(newLevel(role, same.length === 0, same.length === 0 ? 100 : Math.max(0, 100 - used)));
                        onChange({ ...ticket, side: null, tpsl: true, levels });
                    }}
                    className="text-[10.5px] text-blue-400 hover:text-blue-300"
                >
                    + {rows.length ? 'Split into another level' : role === 'tp' ? 'Add take profit' : 'Add stop loss'}
                </button>
                {share > 100 && <div className="text-[10.5px] text-red-400">Sizes add up to {share}%</div>}
            </div>
        );
    };

    return (
        <div aria-label="Manual order" className="w-80 shrink-0 border-l border-border-subtle bg-surface flex flex-col overflow-y-auto">
            <div className="px-4 py-2.5 border-b border-border-subtle bg-surface-elevated flex items-center gap-2">
                <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Manual Order</span>
                <span className="text-[10px] text-gray-600">not owned by any strategy</span>
            </div>
            <div className="p-4 space-y-3">
                {!cashAccount && <>
                <div className="grid grid-cols-2 gap-2">
                    <div className="text-center text-xs py-1.5 rounded-lg bg-surface-elevated border border-border-subtle text-gray-300 capitalize" title="The account's margin policy">
                        {marginPolicy ?? 'cross'}
                    </div>
                    {fixedLeverage != null ? (
                        <div className="text-center text-xs py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/25 text-amber-400 flex items-center justify-center gap-1" title="Leverage is fixed for this symbol">
                            <Lock className="w-3 h-3" aria-hidden />{fixedLeverage}x
                        </div>
                    ) : (
                        <select aria-label="Leverage" value={ticket.leverage} onChange={event => set({ leverage: Number(event.target.value) })} className="text-center text-xs py-1.5 rounded-lg bg-surface-elevated border border-border-subtle text-white">
                            {LEVERAGES.map(value => <option key={value} value={value}>{value}x</option>)}
                        </select>
                    )}
                </div>
                <div className={`text-[11px] leading-relaxed ${fixedLeverage != null ? 'text-amber-400/90' : 'text-gray-500'}`}>
                    {fixed === 'strategy'
                        ? `Used by ${quote?.declared_by.join(', ')}. Leverage stays at ${fixedLeverage}x.`
                        : fixed === 'manual_holding'
                            ? `Your manual position or order is open on this symbol. Leverage stays at ${fixedLeverage}x.`
                            : 'No strategy uses this symbol and nothing of yours is open on it, so leverage is yours to choose. The account must be flat on it to change.'}
                </div>
                </>}
                <div className="flex items-center bg-gray-800 rounded-lg p-0.5 text-sm">
                    {(['limit', 'market'] as const).map(type => (
                        <button key={type} type="button" onClick={() => set({ orderType: type })} className={`flex-1 px-3 py-1 rounded-md text-xs font-medium transition-all ${ticket.orderType === type ? 'bg-surface-overlay text-white shadow' : 'text-gray-500 hover:text-gray-300'}`}>
                            {type === 'limit' ? 'Limit' : 'Market'}
                        </button>
                    ))}
                </div>
                <div className="flex justify-between text-[11px]"><span className="text-gray-500">Available</span><span className="font-mono text-white">{fmt(available)}{unit ? ` ${unit}` : ''}</span></div>
                {ticket.orderType === 'limit' ? (
                    <label className="flex items-center gap-2 bg-surface-overlay border border-border-subtle rounded-lg px-2.5 focus-within:border-blue-500/50">
                        <span className="text-[11px] text-gray-500 shrink-0">Price</span>
                        <input aria-label="Limit price" value={ticket.price} onChange={event => set({ price: event.target.value })} inputMode="decimal" className={inputCls} />
                        <button type="button" onClick={() => last != null && set({ price: String(last) })} className="text-[10px] text-blue-400 shrink-0">Last</button>
                        <span className="text-[10px] text-gray-600">{unit}</span>
                    </label>
                ) : (
                    <div className="flex items-center gap-2 bg-surface-overlay border border-border-subtle rounded-lg px-2.5 py-2 opacity-50 text-xs">
                        <span className="text-[11px] text-gray-500">Price</span><span className="ml-auto text-white">Market</span>
                    </div>
                )}
                <label className="flex items-center gap-2 bg-surface-overlay border border-border-subtle rounded-lg px-2.5 focus-within:border-blue-500/50">
                    <span className="text-[11px] text-gray-500 shrink-0">Size</span>
                    <input aria-label="Size" value={ticket.size} onChange={event => set({ size: event.target.value })} inputMode="decimal" className={inputCls} />
                    <select aria-label="Size unit" value={ticket.unit} onChange={event => set({ unit: event.target.value as 'base' | 'usdt', size: '' })} className="bg-transparent text-[10px] text-gray-400 shrink-0">
                        <option value="base">{base(instrument)}</option>
                        <option value="usdt">{unit || 'Amount'}</option>
                    </select>
                </label>
                <div>
                    <input
                        type="range" min="0" max="100" step="25" defaultValue="0" aria-label={cashAccount ? 'Share of available cash' : 'Share of available margin'}
                        onChange={event => {
                            const share = Number(event.target.value);
                            set({ unit: 'base', size: now.max ? String(Number(((now.max * share) / 100).toPrecision(6))) : '' });
                        }}
                        className="w-full"
                    />
                    <div className="flex justify-between text-[10px] text-gray-600"><span>0%</span><span>25%</span><span>50%</span><span>75%</span><span>100%</span></div>
                </div>
                <label className="flex items-center gap-2 text-xs text-gray-400 cursor-pointer select-none">
                    <input type="checkbox" checked={ticket.tpsl} onChange={event => set({ tpsl: event.target.checked, levels: event.target.checked && ticket.levels.length === 0 ? [newLevel('tp'), newLevel('sl')] : ticket.levels })} className="w-3 h-3" />
                    TP / SL
                </label>
                {ticket.tpsl && (
                    <div className="space-y-3 rounded-lg bg-surface-elevated/60 border border-border-subtle p-2.5">
                        {levelRows('tp')}
                        {levelRows('sl')}
                        <div className="text-[10.5px] text-gray-500 leading-relaxed">
                            Full = whole position · % = part of the entry. Placed when the entry fills; they close only this manual position. Triggers on the venue's last price.
                        </div>
                        {strategySide && (
                            <div className="text-[10.5px] leading-relaxed text-amber-300/90 bg-amber-500/5 border border-amber-500/20 rounded-md p-2">
                                Strategies hold <b>{strategySide.toUpperCase()}</b> {qty(Math.abs(strategyNet))} here.{' '}
                                A {strategySide === 'short' ? 'long' : 'short'}'s TP/SL go out as plain orders sized to your manual amount, not reduce-only, and need margin.
                                When one fills the bot cancels the other; if the bot is offline at that moment, the one left can open a new position.{' '}
                                A {strategySide === 'short' ? 'short' : 'long'}'s TP/SL are reduce-only.
                            </div>
                        )}
                    </div>
                )}
                <div className="space-y-1 text-[11px] border-t border-border-subtle pt-3">
                    <div className="flex justify-between"><span className="text-gray-500">Size</span><span className="font-mono text-gray-200">{now.quantity ? qty(now.quantity) : '—'} <span className="text-gray-600">/ max {now.max ? qty(now.max) : '—'}</span></span></div>
                    <div className="flex justify-between"><span className="text-gray-500">Notional</span><span className="font-mono text-gray-200">{now.notional ? fmt(now.notional) : '—'}</span></div>
                    <div className="flex justify-between"><span className="text-gray-500">{cashAccount ? 'Cost' : 'Margin'}</span><span className={`font-mono ${available != null && now.margin > available ? 'text-red-400' : 'text-gray-200'}`}>{now.margin ? fmt(now.margin) : '—'}</span></div>
                    {now.margin > 0 && afterMargin != null && (
                        <div className="flex justify-between"><span className="text-gray-500">Available after</span><span className={`font-mono ${afterMargin < (available ?? 0) * 0.5 ? 'text-amber-300' : 'text-gray-200'}`}>{fmt(afterMargin)}</span></div>
                    )}
                    {now.margin > 0 && available != null && now.margin > available * 0.5 && (
                        <div className="text-[10.5px] text-amber-300/90">Uses over half the {cashAccount ? 'cash' : 'margin'} this account's strategies can also draw on.</div>
                    )}
                    {liquidation != null && (
                        <div className="flex justify-between"><span className="text-gray-500">Est. liquidation <span className="text-gray-600">(cross, rough)</span></span><span className="font-mono text-gray-300">{fmt(liquidation, quote?.price_precision ?? 2)}</span></div>
                    )}
                    {preview != null && (
                        <div className="flex justify-between">
                            <span className="text-gray-500">SL risk{ticket.side ? '' : previewSide ? ` (${previewSide})` : ''}</span>
                            <span className="font-mono text-amber-300">
                                {fmt(preview.amount)}{wallet ? ` · ${((preview.amount / wallet) * 100).toFixed(2)}%` : ''}
                                {equity ? <span className="text-gray-600"> / eq {((preview.amount / equity) * 100).toFixed(2)}%</span> : null}
                                {preview.coverage < 0.999 && <span className="text-amber-400"> · covers {Math.round(preview.coverage * 100)}%</span>}
                            </span>
                        </div>
                    )}
                </div>
                {ticket.side ? (
                    <div className="rounded-lg border border-violet-500/30 bg-violet-500/10 p-3 space-y-2">
                        <div className="text-xs">
                            <span className={`font-semibold ${sideCls(ticket.side)}`}>{ticket.side.toUpperCase()}</span>{' '}
                            <span className="text-white">{instrument} {qty(now.quantity)}</span>
                            <div className="text-gray-400 mt-0.5">
                                {ticket.orderType === 'limit' ? `Limit ${fmt(now.price, quote?.price_precision ?? 2)}` : 'Market'}{cashAccount ? '' : ` · ${fixedLeverage ?? ticket.leverage}x`}
                                {ticket.tpsl && levelsForOrder(ticket.levels).length > 0 && ` · ${levelsForOrder(ticket.levels).map(level => `${level.role.toUpperCase()} ${level.price}${level.size ? ` ${Math.round(level.size * 100)}%` : ''}`).join(' / ')}`}
                            </div>
                            <div className="text-[10.5px] text-violet-300/80 mt-1">Recorded as a manual position. No strategy signal touches it.</div>
                        </div>
                        <div className="flex gap-2">
                            <button type="button" disabled={sending} onClick={() => onPlace(ticket.side as Side)} className="flex-1 py-1.5 bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white text-xs font-semibold rounded-lg shadow-glow-sm">
                                {sending ? 'Sending…' : 'Place order'}
                            </button>
                            <button type="button" onClick={() => set({ side: null })} className="px-3 py-1.5 text-xs text-gray-400 hover:text-white rounded-lg hover:bg-surface-overlay">Back</button>
                        </div>
                    </div>
                ) : (
                    <>
                        {refusedLong && refusedLong === refusedShort && (ticket.size || ticket.price) && (
                            <div className="text-[11px] text-red-400 bg-red-500/10 border border-red-500/20 rounded-lg px-2.5 py-2">{refusedLong}</div>
                        )}
                        <div className={`grid ${cashAccount ? 'grid-cols-1' : 'grid-cols-2'} gap-2`}>
                            <button type="button" disabled={!!refusedLong} title={refusedLong ?? undefined} onClick={() => onChange({ ...ticket, side: 'long' })} className="py-2 bg-green-600 hover:bg-green-500 disabled:bg-green-900/30 disabled:text-green-800 text-white text-xs font-semibold rounded-lg transition-all">{cashAccount ? 'Buy' : 'Buy / Long'}</button>
                            {!cashAccount && <button type="button" disabled={!!refusedShort} title={refusedShort ?? undefined} onClick={() => onChange({ ...ticket, side: 'short' })} className="py-2 bg-red-600 hover:bg-red-500 disabled:bg-red-900/30 disabled:text-red-800 text-white text-xs font-semibold rounded-lg transition-all">Sell / Short</button>}
                        </div>
                    </>
                )}
                <CommandFailure message={failure} />
            </div>
        </div>
    );
};
