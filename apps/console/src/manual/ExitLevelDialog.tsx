import { useState } from 'react';
import { base, fmt, qty, type ExitEstimate, type Side } from './model';
import { PnlEstimate } from './PnlEstimate';
import type { ExitLevelInput } from '../services/api';

export interface LevelEdit {
    instrument: string;
    role: 'tp' | 'sl';
    price: number;
    kind: 'limit' | 'market';
    full: boolean;
    /** Empty for a new TP: its size must be chosen explicitly. */
    percent: string;
    target: { kind: 'position'; positionId: number; exitId?: string } | { kind: 'entry'; index?: number };
}

export const ExitLevelDialog = ({ edit, quantity, precision, estimate, currency, onSave, onClose }: {
    edit: LevelEdit;
    quantity: number;
    precision: number;
    currency: string;
    estimate: (price: number, size: number | null) => ExitEstimate & { side: Side | null };
    onSave: (level: ExitLevelInput) => Promise<string | null>;
    onClose: () => void;
}) => {
    const [price, setPrice] = useState(String(edit.price));
    const [full, setFull] = useState(edit.full);
    const [size, setSize] = useState(edit.percent);
    const [unit, setUnit] = useState<'percent' | 'base'>('percent');
    const [kind, setKind] = useState(edit.kind);
    const [busy, setBusy] = useState(false);
    const [failure, setFailure] = useState<string | null>(null);
    const fraction = full ? 1 : unit === 'percent' ? Number(size) / 100 : quantity > 0 ? Number(size) / quantity : NaN;
    const validPrice = Number.isFinite(Number(price)) && Number(price) > 0;
    const validSize = full || (size.trim() !== '' && Number.isFinite(fraction) && fraction > 0 && fraction <= 1);
    const preview = estimate(Number(price), full ? null : validSize ? fraction : NaN);
    const chooseShare = (percent: number) => {
        setFull(percent === 100);
        setUnit('percent');
        setSize(String(percent));
    };
    const save = async () => {
        if (busy || !validPrice || !validSize) return;
        setBusy(true);
        const problem = await onSave({ role: edit.role, kind: edit.role === 'sl' ? 'market' : kind, price: Number(price), ...(full ? {} : { size: fraction }) });
        setBusy(false);
        if (problem) setFailure(problem);
        else onClose();
    };
    return (
        <div className="fixed inset-0 z-50 bg-black/30">
        <div role="dialog" aria-modal="true" aria-label="Edit TP / SL" onKeyDown={event => {
            if (event.key === 'Escape' && !busy) onClose();
            if (event.key === 'Tab') {
                const controls = [...event.currentTarget.querySelectorAll<HTMLElement>('input:not(:disabled), select:not(:disabled), button:not(:disabled)')];
                const first = controls[0], last = controls.at(-1);
                if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
                if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
            }
        }} className="fixed left-1/2 -translate-x-1/2 bottom-6 z-[60] w-[calc(100%-2rem)] max-w-md rounded-xl border border-violet-500/40 bg-surface-elevated p-4 text-sm text-gray-200 shadow-card-hover space-y-3">
            <div>
                <div className="font-semibold">{edit.role.toUpperCase()} · {edit.instrument}</div>
                <p className="text-xs text-gray-400 mt-1">{edit.target.kind === 'position' ? `Position #${edit.target.positionId}` : 'New entry · submit with order'} · {quantity > 0 ? `${qty(quantity)} ${base(edit.instrument)}` : 'entry size not set'}</p>
            </div>
            <label className="flex items-center gap-3 text-xs text-gray-400">Price
                <input aria-label="Exit price" disabled={busy} autoFocus value={price} onChange={event => setPrice(event.target.value)} inputMode="decimal" className="ml-auto w-36 rounded border border-border-subtle bg-surface px-2 py-1.5 text-right text-white font-mono" />
            </label>
            <div className="flex gap-2 text-xs">
                <button type="button" aria-pressed={full} disabled={busy} onClick={() => setFull(true)} className={`rounded px-3 py-1.5 ${full ? 'bg-blue-600 text-white' : 'bg-surface text-gray-400'}`}>Full</button>
                <button type="button" aria-pressed={!full} disabled={busy} onClick={() => setFull(false)} className={`rounded px-3 py-1.5 ${!full ? 'bg-blue-600 text-white' : 'bg-surface text-gray-400'}`}>Partial</button>
                {full && <span className="self-center text-gray-400">100% · remaining size</span>}
            </div>
            <label className="block space-y-2 text-xs text-gray-400">
                <span className="flex justify-between"><span>Share of position</span><output aria-label="Exit selected share" className="font-mono text-white">{full ? '100% · Full' : validSize ? `${qty(fraction * 100)}%` : 'Choose size'}</output></span>
                <input type="range" aria-label="Exit percentage" min="0" max="100" step="1" disabled={busy}
                    value={full ? 100 : validSize ? fraction * 100 : 0}
                    aria-valuetext={full ? '100% · Full' : validSize ? `${qty(fraction * 100)}%` : 'No share selected'}
                    onChange={event => chooseShare(Number(event.target.value))}
                    title="Drag to choose the share in 1% steps" className="w-full accent-blue-500" />
            </label>
            <div role="group" aria-label="Exit share" className="flex gap-1">
                {[25,50,75,100].map(percent=><button key={percent} type="button" disabled={busy} aria-pressed={full ? percent===100 : unit==='percent'&&Number(size)===percent} onClick={()=>chooseShare(percent)} className={`flex-1 rounded border px-2 py-1 text-xs ${(full?percent===100:unit==='percent'&&Number(size)===percent)?'border-blue-500 bg-blue-500/15 text-blue-200':'border-border-subtle text-gray-400 hover:text-white'}`}>{percent}%</button>)}
            </div>
            {!full && <div className="flex gap-2">
                <input aria-label="Exit size" disabled={busy} value={size} onChange={event => setSize(event.target.value)} inputMode="decimal" placeholder="Choose size" className="min-w-0 flex-1 rounded border border-border-subtle bg-surface px-2 py-1.5 text-right font-mono" />
                <select aria-label="Exit size unit" disabled={busy} value={unit} onChange={event => { setUnit(event.target.value as 'percent' | 'base'); setSize(''); }} className="rounded bg-surface px-2 text-xs">
                    <option value="percent">%</option><option value="base">{base(edit.instrument)}</option>
                </select>
            </div>}
            {edit.role === 'tp' && <label className="flex justify-between text-xs text-gray-400">Order type<select aria-label="Exit order type" disabled={busy} value={kind} onChange={event => setKind(event.target.value as 'limit' | 'market')} className="rounded bg-surface px-2 py-1 text-white"><option value="limit">Limit</option><option value="market">Market</option></select></label>}
            <p className="text-xs text-gray-400">{full ? 'Full' : validSize ? `${fmt(fraction * 100)}%` : 'Choose a size from 0 to 100%'} · {preview.quantity != null ? `${qty(preview.quantity)} ${base(edit.instrument)}` : 'quantity —'} · {validPrice ? fmt(Number(price), precision) : 'price —'}</p>
            <div><PnlEstimate label="Exit estimated PnL" estimate={preview} currency={currency} asset={base(edit.instrument)} />{edit.target.kind === 'entry' && preview.side && <span className="text-[10px] text-gray-500"> · Assumes {preview.side.toUpperCase()}</span>}</div>
            {failure && <p role="alert" className="text-xs text-red-300">{failure}</p>}
            <div className="flex justify-end gap-2">
                <button type="button" disabled={busy || !validPrice || !validSize} onClick={() => { void save(); }} className="rounded bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-40">{busy ? 'Saving…' : edit.target.kind === 'position' ? 'Save level' : 'Use for entry'}</button>
                <button type="button" disabled={busy} onClick={onClose} className="rounded px-3 py-1.5 text-xs text-gray-400">Cancel</button>
            </div>
        </div>
        </div>
    );
};
