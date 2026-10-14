import { useState } from 'react';
import { Ban, Plus, X } from 'lucide-react';
import type { EntryBlock } from '../types';
import type { EntryBlockInput } from '../services/api';
import { CommandFailure } from './CommandFailure';
import { activeBlocks } from '../utils/entryBlocks';

const SCOPE_LABEL: Record<EntryBlock['scope'], string> = { strategy: 'Strategy', instrument: 'Symbol', bot: 'Whole bot' };

const when = (value: string | null) => (value ? new Date(value).toLocaleString('sv-SE', { hour12: false }).slice(0, 16) : '—');

export const BlockBadge = ({ blocks, strategyId, symbol }: { blocks: EntryBlock[] | undefined; strategyId: string; symbol: string }) => {
    const block = activeBlocks(blocks, strategyId, symbol)[0];
    if (!block) return null;
    return (
        <span title={block.reason ?? undefined} className="inline-flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded bg-orange-500/15 text-orange-300 border border-orange-500/25">
            <Ban className="w-3 h-3" aria-hidden />Entries blocked
        </span>
    );
};

/** The block that applies here, shown above the chart with a way to lift it. */
export const EntryBlockBanner = ({ block, onLift, lifting }: { block: EntryBlock; onLift: () => void; lifting: boolean }) => (
    <div role="status" className="flex items-center gap-2 px-4 py-2 bg-orange-500/10 border-b border-orange-500/20 text-orange-300 text-sm shrink-0">
        <Ban className="w-4 h-4 shrink-0" aria-hidden />
        New entries blocked ({SCOPE_LABEL[block.scope].toLowerCase()}) {block.ends_at ? `until ${when(block.ends_at)}` : 'until lifted'}
        {block.reason ? ` — ${block.reason}` : ''}
        <button type="button" disabled={lifting} onClick={onLift} className="ml-auto text-xs text-orange-200/70 hover:text-white disabled:opacity-50">
            {lifting ? 'Lifting…' : 'Lift now'}
        </button>
    </div>
);

export const EntryBlocksTable = ({ blocks, onNew, onLift, pending }: {
    blocks: EntryBlock[];
    onNew: () => void;
    onLift: (block: EntryBlock) => void;
    pending: (blockId: number) => boolean;
}) => {
    const tone: Record<string, string> = { active: 'text-orange-300', scheduled: 'text-gray-300', ended: 'text-gray-600', lifted: 'text-gray-600' };
    const rows = [...blocks].sort((a, b) => b.starts_at.localeCompare(a.starts_at));
    return (
        <div className="h-full overflow-auto">
            <div className="flex items-center gap-2 px-3 py-2 border-b border-border-subtle">
                <span className="text-[11px] text-gray-500">Strategy signals cannot open or add while a block is active. Exits, stop losses and reductions keep running.</span>
                <button type="button" onClick={onNew} className="ml-auto flex items-center gap-1 px-2.5 py-1 text-xs rounded border border-orange-500/30 text-orange-300 hover:bg-orange-500/10">
                    <Plus className="w-3 h-3" aria-hidden />New block
                </button>
            </div>
            <table className="w-full text-left text-xs text-gray-400">
                <thead className="text-[11px] uppercase text-gray-500 sticky top-0 bg-surface-elevated border-b border-border-subtle">
                    <tr>{['Status', 'Scope', 'Target', 'From', 'Until', 'Operator entries', 'Pending entry orders', 'Reason', 'Set at', ''].map(h => <th key={h} className="px-3 py-1.5 font-semibold">{h}</th>)}</tr>
                </thead>
                <tbody>
                    {rows.map(block => {
                        const status = block.status ?? 'active';
                        return (
                            <tr key={block.block_id} className="border-b border-border-subtle table-row-hover">
                                <td className={`px-3 py-1.5 font-semibold ${tone[status]}`}>{status}</td>
                                <td className="px-3 py-1.5">{SCOPE_LABEL[block.scope]}</td>
                                <td className="px-3 py-1.5 font-mono text-gray-300">{block.target ?? '—'}</td>
                                <td className="px-3 py-1.5 font-mono whitespace-nowrap">{when(block.starts_at)}</td>
                                <td className="px-3 py-1.5 font-mono whitespace-nowrap">{block.lifted_at ? `${when(block.lifted_at)} (lifted)` : block.ends_at ? when(block.ends_at) : 'until lifted'}</td>
                                <td className="px-3 py-1.5">{block.include_operator ? 'blocked' : 'allowed'}</td>
                                <td className="px-3 py-1.5">{block.cancel_pending ? (block.cancelled_at ? 'cancelled at start' : 'cancel at start') : 'kept'}</td>
                                <td className="px-3 py-1.5 text-gray-300">{block.reason ?? '—'}</td>
                                <td className="px-3 py-1.5 font-mono whitespace-nowrap">{when(block.created_at)}</td>
                                <td className="px-3 py-1.5">
                                    {(status === 'active' || status === 'scheduled') && (
                                        <button type="button" disabled={pending(block.block_id)} onClick={() => onLift(block)} className="text-[10px] text-blue-400 hover:text-blue-300 disabled:opacity-50">
                                            {status === 'active' ? 'Lift now' : 'Cancel'}
                                        </button>
                                    )}
                                </td>
                            </tr>
                        );
                    })}
                    {rows.length === 0 && <tr><td colSpan={10} className="px-3 py-6 text-center text-gray-600">No entry blocks</td></tr>}
                </tbody>
            </table>
        </div>
    );
};

const HOURS = [['1h', 1], ['4h', 4], ['12h', 12], ['24h', 24], ['Until lifted', 0]] as const;

/** Set a period in which new entries are held back. Exits never are. */
export const EntryBlockModal = ({ strategyId, symbol, strategiesOnSymbol, botStrategies, onSave, onClose, sending, failure }: {
    strategyId: string;
    symbol: string;
    strategiesOnSymbol: string[];
    botStrategies: number;
    onSave: (block: EntryBlockInput) => void;
    onClose: () => void;
    sending: boolean;
    failure: string | null;
}) => {
    const [scope, setScope] = useState<EntryBlockInput['scope']>('strategy');
    const [later, setLater] = useState(false);
    const [from, setFrom] = useState('');
    const [hours, setHours] = useState<number>(4);
    const [until, setUntil] = useState('');
    const [reason, setReason] = useState('');
    const [cancelPending, setCancelPending] = useState(true);
    const [operatorToo, setOperatorToo] = useState(false);

    const startsAt = later && from ? new Date(from) : null;
    const endsAt = until ? new Date(until) : null;
    const invalid = (later && !startsAt) || (endsAt && endsAt.getTime() <= (startsAt ?? new Date()).getTime());

    const save = () => {
        onSave({
            scope,
            ...(scope === 'bot' ? {} : { target: scope === 'strategy' ? strategyId : symbol }),
            ...(startsAt ? { starts_at: startsAt.toISOString() } : {}),
            ...(endsAt ? { ends_at: endsAt.toISOString() } : hours ? { duration_seconds: hours * 3600 } : {}),
            cancel_pending: cancelPending,
            include_operator: operatorToo,
            ...(reason.trim() ? { reason: reason.trim() } : {}),
        });
    };

    const option = (value: EntryBlockInput['scope'], label: string, sub: string) => (
        <label className={`flex items-start gap-2.5 p-2.5 rounded-lg border cursor-pointer ${scope === value ? 'border-orange-500/40 bg-orange-500/10' : 'border-border-subtle hover:border-border-hover'}`}>
            <input type="radio" name="block-scope" checked={scope === value} onChange={() => setScope(value)} className="mt-0.5" />
            <span><span className="text-sm text-white">{label}</span><span className="block text-xs text-gray-500">{sub}</span></span>
        </label>
    );

    return (
        <div className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4" onClick={onClose}>
            <div role="dialog" aria-label="Block new entries" className="bg-surface border border-border-subtle rounded-2xl shadow-card-hover w-full max-w-md max-h-[90vh] overflow-y-auto" onClick={event => event.stopPropagation()}>
                <div className="flex justify-between items-center p-5 border-b border-border-subtle">
                    <h2 className="text-lg font-bold text-white">Block new entries</h2>
                    <button type="button" aria-label="Close" onClick={onClose} className="text-gray-500 hover:text-white p-1.5 rounded-lg hover:bg-surface-elevated"><X className="w-5 h-5" /></button>
                </div>
                <div className="p-5 space-y-4">
                    <div className="space-y-2">
                        <span className="block text-xs text-gray-500 font-medium">Scope</span>
                        {option('strategy', `This strategy · ${strategyId}`, `Only ${strategyId}, on every symbol it trades`)}
                        {option('instrument', `This symbol · ${symbol}`, `Every strategy on ${symbol}${strategiesOnSymbol.length > 1 ? ` (${strategiesOnSymbol.join(', ')})` : ''}`)}
                        {option('bot', 'Whole bot', `All ${botStrategies} strategies on this account`)}
                    </div>
                    <div className="space-y-2">
                        <span className="block text-xs text-gray-500 font-medium">When</span>
                        <div className="flex items-center bg-gray-800 rounded-lg p-0.5">
                            {([[false, 'Starting now'], [true, 'Schedule']] as const).map(([value, label]) => (
                                <button key={label} type="button" onClick={() => setLater(value)} className={`flex-1 px-3 py-1 rounded-md text-xs font-medium ${later === value ? 'bg-surface-overlay text-white' : 'text-gray-500'}`}>{label}</button>
                            ))}
                        </div>
                        {later && (
                            <label className="block"><span className="block text-[11px] text-gray-500 mb-1">From</span>
                                <input type="datetime-local" aria-label="From" value={from} onChange={event => setFrom(event.target.value)} className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm" />
                            </label>
                        )}
                        <div className="flex gap-1.5 flex-wrap">
                            {HOURS.map(([label, value]) => (
                                <button key={label} type="button" onClick={() => { setHours(value); setUntil(''); }} className={`px-2.5 py-1 text-xs rounded-lg border ${hours === value && !until ? 'border-orange-500/40 text-orange-300 bg-orange-500/10' : 'border-border-subtle text-gray-400 hover:text-white'}`}>{label}</button>
                            ))}
                        </div>
                        <label className="block"><span className="block text-[11px] text-gray-500 mb-1">Or until</span>
                            <input type="datetime-local" aria-label="Until" value={until} onChange={event => setUntil(event.target.value)} className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm" />
                        </label>
                    </div>
                    <label className="block"><span className="block text-xs text-gray-500 mb-1.5 font-medium">Reason</span>
                        <input value={reason} onChange={event => setReason(event.target.value)} placeholder="e.g. US CPI release" className="w-full bg-surface-elevated border border-border-subtle rounded-lg px-3 py-2 text-white text-sm placeholder-gray-600 focus:outline-none focus:border-blue-500/50" />
                    </label>
                    <div className="space-y-2">
                        <label className="flex items-center gap-2 text-sm text-gray-300"><input type="checkbox" checked={cancelPending} onChange={event => setCancelPending(event.target.checked)} /> Cancel resting entry orders when it starts</label>
                        <label className="flex items-center gap-2 text-sm text-gray-300"><input type="checkbox" checked={operatorToo} onChange={event => setOperatorToo(event.target.checked)} /> Also block my manual entries (Bots and Manual)</label>
                    </div>
                    <div className="text-xs text-gray-500 bg-surface-elevated rounded-lg p-3 leading-relaxed">
                        Signals that fire during the block are skipped, not saved for later. Exits, stop losses, take profits and reductions keep running. The block survives restarts and stays in the history.
                        {scope === 'strategy' && ' A strategy block never covers your Manual positions.'}
                    </div>
                    <CommandFailure message={failure} />
                </div>
                <div className="p-4 border-t border-border-subtle flex justify-end gap-2">
                    <button type="button" onClick={onClose} className="px-4 py-2 text-sm text-gray-500 hover:text-white rounded-lg hover:bg-surface-overlay">Cancel</button>
                    <button type="button" disabled={sending || !!invalid} onClick={save} className="px-4 py-2 text-sm bg-orange-600 hover:bg-orange-500 disabled:opacity-50 text-white rounded-lg">
                        {sending ? 'Blocking…' : 'Block entries'}
                    </button>
                </div>
            </div>
        </div>
    );
};
