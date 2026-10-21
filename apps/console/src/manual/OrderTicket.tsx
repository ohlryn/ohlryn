import { Crosshair, Lock, X } from 'lucide-react';
import type { EntryBlock, ManualQuote } from '../types';
import {
    base,
    estimatedLiquidation,
    figures,
    fmt,
    levelsForOrder,
    newLevel,
    onItsSide,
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
const inputCls = 'flex-1 min-w-0 bg-transparent py-1.5 text-xs text-white text-right font-mono focus:outline-none';
const sideCls = (side: Side) => (side === 'long' ? 'text-green-400' : 'text-red-400');
const positive = (value: number | null): value is number => value != null && Number.isFinite(value) && value > 0;

interface Props {
    instrument: string;
    ticket: TicketState;
    onChange: (next: TicketState) => void;
    onPickLevel?: (role: 'tp' | 'sl', index: number) => void;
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
export const OrderTicket = ({ instrument, ticket, onChange, onPickLevel, quote, available, wallet, equity, marginPolicy, blocks, onPlace, sending, failure }: Props) => {
    // A cash account has no margin mode, leverage or short side, and buys at cost.
    const venue = useVenue();
    const { unit, cashAccount } = venue;
    const last = quote?.price ?? null;
    const set = (patch: Partial<TicketState>) => onChange({ ...ticket, ...patch, side: patch.side ?? null });
    const setLevel = (index: number, patch: Partial<DraftLevel>) =>
        onChange({ ...ticket, side: null, levels: ticket.levels.map((level, i) => (i === index ? { ...level, ...patch } : level)) });
    const fixed = quote?.leverage_fixed_by ?? null;
    const fixedLeverage = fixed ? quote?.leverage ?? null : null;
    const sizedTicket = fixedLeverage != null ? { ...ticket, leverage: fixedLeverage } : ticket;
    const now = figures(sizedTicket, last, available);
    const refusedLong = refusal('long', sizedTicket, now, quote, available, blocks, instrument, venue);
    const refusedShort = refusal('short', sizedTicket, now, quote, available, blocks, instrument, venue);
    const strategyNet = quote?.strategy_net ?? 0;
    const strategySide: Side | null = Math.abs(strategyNet) > 1e-12 ? (strategyNet > 0 ? 'long' : 'short') : null;
    const guessSide = (): Side | null => {
        const stop = Number(ticket.levels.find(level => level.role === 'sl' && positive(Number(level.price)))?.price);
        const target = Number(ticket.levels.find(level => level.role === 'tp' && positive(Number(level.price)))?.price);
        if (stop) return stop < now.price ? 'long' : 'short';
        if (target) return target > now.price ? 'long' : 'short';
        return null;
    };
    const previewSide = ticket.side ?? (cashAccount ? 'long' : guessSide());
    // Blank levels are omitted from the entry; any entered SL must be usable
    // before its plan can be described as a loss estimate.
    const stops = ticket.levels.filter(level => level.role === 'sl' && level.price.trim() !== '');
    const stopShare = stops.filter(level => !level.full).reduce((sum, level) => sum + Number(level.pct), 0);
    const previewIssue = (() => {
        if (!positive(now.price)) return 'Enter a valid entry price to estimate SL loss.';
        if (!positive(now.quantity)) return 'Enter a valid size to estimate SL loss.';
        if (stops.length === 0) return 'Add an SL price to estimate loss.';
        if (!previewSide || stopShare > 100 || stops.filter(level => level.full).length > 1 || stops.some(level =>
            !positive(Number(level.price)) || Number(level.price) === now.price
            || !onItsSide(previewSide, 'sl', now.price, Number(level.price))
            || (!level.full && !positive(Number(level.pct))))) return 'Check SL prices and sizes to estimate loss.';
        return null;
    })();
    const preview = ticket.tpsl && previewSide && !previewIssue
        ? stopRisk(previewSide, now.price, now.quantity, stops
            .map(level => ({ price: Number(level.price), full: level.full, quantity: (now.quantity * (Number(level.pct) || 0)) / 100 })))
        : null;
    const riskPct = (balance: number | null) => preview && positive(balance) ? `${fmt((preview.amount / balance) * 100)}%` : '—';
    const liquidation = previewSide && !cashAccount ? estimatedLiquidation(previewSide, now.price, now.quantity, now.margin, available) : null;
    const afterMargin = available != null ? available - now.margin : null;

    const levelRows = (role: 'tp' | 'sl') => {
        const rows = ticket.levels.map((level, index) => ({ level, index })).filter(row => row.level.role === role);
        const share = rows.filter(row => !row.level.full).reduce((sum, row) => sum + (Number(row.level.pct) || 0), 0);
        const color = role === 'tp' ? 'text-green-400' : 'text-red-400';
        return (
            <div className="space-y-1">
                <div className="flex items-center justify-between">
                    <span className={`text-[11px] font-medium ${color}`}>{role === 'tp' ? 'Take profit' : 'Stop loss'}</span>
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
                        levels.push(role === 'tp' ? { ...newLevel(role, false, 0), pct: '' } : newLevel(role, same.length === 0, same.length === 0 ? 100 : Math.max(0, 100 - used)));
                        onChange({ ...ticket, side: null, tpsl: true, levels });
                    }}
                    className="text-[10.5px] text-blue-400 hover:text-blue-300"
                >
                    + {rows.length ? 'Split into another level' : role === 'tp' ? 'Add take profit' : 'Add stop loss'}
                </button>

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
                        {onPickLevel && <button type="button" aria-label={`Pick ${role.toUpperCase()} ${n + 1} on chart`} title={`Choose ${role.toUpperCase()} price for the new entry`} onClick={() => onPickLevel(role, index)} className="shrink-0 text-blue-400 hover:text-blue-300"><Crosshair className="w-3.5 h-3.5" /></button>}
                        {role === 'tp' && (
                            <select aria-label={`tp order type ${n + 1}`} value={level.kind} onChange={event => setLevel(index, { kind: event.target.value as 'limit' | 'market' })} className="w-14 shrink-0 bg-gray-800 rounded-md px-1 py-1 text-[11px] text-gray-300"><option value="limit">Limit</option><option value="market">Market</option></select>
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
                {share > 100 && <div className="text-[10.5px] text-red-400">Sizes add up to {share}%</div>}
            </div>
        );
    };

    return (
        <div aria-label="Manual order" className="w-80 shrink-0 border-l border-border-subtle bg-surface flex flex-col min-h-0">
            <div className="px-3 py-2 border-b border-border-subtle flex items-center gap-2 shrink-0">
                <span className="text-xs font-semibold text-gray-300 uppercase tracking-wider">New Entry</span>
                {!cashAccount && <>
                    <span className="text-[11px] text-gray-500 capitalize" title="The account's margin policy">{marginPolicy ?? 'cross'}</span>
                    {fixedLeverage != null ? <span className="ml-auto text-[11px] text-amber-400 flex items-center gap-1" title="Leverage is fixed for this symbol"><Lock className="w-3 h-3" />{fixedLeverage}x</span> : <select aria-label="Leverage" value={ticket.leverage} onChange={event => set({ leverage: Number(event.target.value) })} className="ml-auto bg-surface-overlay text-xs rounded px-1">{LEVERAGES.map(value => <option key={value} value={value}>{value}x</option>)}</select>}
                </>}
            </div>
            <div aria-label="Entry inputs" className="min-h-0 flex-1 overflow-y-auto p-3 space-y-2">
                <div className="flex items-center bg-gray-800 rounded-lg p-0.5 text-sm">
                    {(['limit', 'market'] as const).map(type => (
                        <button key={type} type="button" onClick={() => set({ orderType: type })} className={`flex-1 px-3 py-1 rounded-md text-xs font-medium transition-all ${ticket.orderType === type ? 'bg-surface-overlay text-white shadow' : 'text-gray-500 hover:text-gray-300'}`}>
                            {type === 'limit' ? 'Limit' : 'Market'}
                        </button>
                    ))}
                </div>
                <div className="flex justify-between text-[11px]"><span className="text-gray-500">Available</span><span className="font-mono text-gray-300">{fmt(available)}{unit ? ` ${unit}` : ''}</span></div>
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
                        className="w-full h-3"
                    />

                </div>
                <label className="flex items-center gap-2 text-xs text-gray-400 cursor-pointer select-none">
                    <input aria-label="TP / SL" type="checkbox" checked={ticket.tpsl} onChange={event => set({ tpsl: event.target.checked, levels: event.target.checked && ticket.levels.length === 0 ? [{ ...newLevel('tp', false, 0), pct: '' }, newLevel('sl')] : ticket.levels })} className="w-3 h-3" />
                    TP / SL <span className="ml-auto text-[10px] text-gray-500" title={strategySide ? `Strategies hold ${strategySide.toUpperCase()} ${qty(Math.abs(strategyNet))}. Opposite-side exits are plain orders, not reduce-only; the surviving exit can open a position if the bot is offline.` : 'These settings are submitted with the new entry; nothing is placed until you submit.'}>with new entry</span>
                </label>
                {ticket.tpsl && (
                    <div className="space-y-2 rounded-lg bg-surface-elevated/60 border border-border-subtle p-2">
                        {levelRows('tp')}
                        {levelRows('sl')}

                    </div>
                )}
            </div>
            <div className="shrink-0 border-t border-border-subtle p-3 space-y-2">
                <div className="flex justify-between gap-2 text-[11px]" title={`Notional ${fmt(now.notional)} · Available after ${fmt(afterMargin)} · Est. liquidation ${fmt(liquidation)}`}>
                    <span className="text-gray-500">Qty <span className="font-mono text-gray-300">{now.quantity ? qty(now.quantity) : '—'} {base(instrument)}</span></span>
                    <span className="text-gray-500">{cashAccount ? 'Cost' : 'Margin'} <span className={`font-mono ${available != null && now.margin > available ? 'text-red-400' : 'text-gray-300'}`}>{now.margin ? fmt(now.margin) : '—'}</span></span>
                </div>
                {ticket.tpsl && (
                    <section aria-label="SL risk preview" className="rounded-lg border border-amber-500/20 bg-amber-500/5 p-2 space-y-1 text-[11px]">
                        <div className="flex flex-wrap justify-between gap-1">
                            <span className="font-medium text-gray-200" title="Estimate excludes fees and slippage">SL risk preview</span>
                            {previewSide && <span className="text-gray-400">{ticket.side ? '' : 'Assumes '}{previewSide.toUpperCase()} entry</span>}
                        </div>
                        <dl className="grid grid-cols-[1fr_auto] gap-x-2 gap-y-1">
                            <dt className="text-gray-400">Estimated loss at SL</dt>
                            <dd className="font-mono text-amber-300 text-right">{preview ? `${fmt(preview.amount)}${unit ? ` ${unit}` : ''}` : '—'}</dd>
                            <dt className="text-gray-400">Wallet balance risk</dt>
                            <dd className="font-mono text-gray-200 text-right">{riskPct(wallet)}</dd>
                            <dt className="text-gray-400">Equity risk</dt>
                            <dd className="font-mono text-gray-200 text-right">{riskPct(equity)}</dd>
                            <dt className="text-gray-400">SL coverage</dt>
                            <dd className="font-mono text-gray-200 text-right">{preview ? `${Math.round(preview.coverage * 100)}% of entry size` : '—'}</dd>
                        </dl>
                        {previewIssue && <p className="text-gray-400">{previewIssue}</p>}
                        {preview && (!positive(wallet) || !positive(equity)) && <p className="text-gray-400">Account risk needs a positive wallet balance / equity. Unavailable ratios are shown as —.</p>}
                        {preview && preview.coverage < 0.999 && <p className="text-amber-300">Loss shown is for the covered size only. The rest has no SL.</p>}
                    </section>
                )}
                {ticket.side ? (
                    <div className="rounded-lg border border-violet-500/30 bg-violet-500/10 p-2 space-y-1">
                        <div className="text-xs">
                            <span className={`font-semibold ${sideCls(ticket.side)}`}>{ticket.side.toUpperCase()}</span>{' '}
                            <span className="text-white">{instrument} {qty(now.quantity)}</span>
                            <div className="text-gray-400 mt-0.5">
                                {ticket.orderType === 'limit' ? `Limit ${fmt(now.price, quote?.price_precision ?? 2)}` : 'Market'}{cashAccount ? '' : ` · ${fixedLeverage ?? ticket.leverage}x`}
                                {ticket.tpsl && levelsForOrder(ticket.levels).length > 0 && ` · ${levelsForOrder(ticket.levels).map(level => `${level.role.toUpperCase()} ${level.price}${level.size ? ` ${Math.round(level.size * 100)}%` : ''}`).join(' / ')}`}
                            </div>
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
