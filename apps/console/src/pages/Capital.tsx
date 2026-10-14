import { useState, useEffect, useCallback, type ReactNode } from 'react';
import { useParams, Link } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import {
    getCapital,
    addManualCashFlowWindow,
    editManualCashFlowWindow,
    deleteManualCashFlowWindow,
} from '../services/api';
import type { CapitalPageData, ManualCashFlowWindow, CashFlowEntry } from '../types';
import { Wallet, BarChart3, TrendingDown, RefreshCw, Plus, Trash2, Pencil, X, ArrowLeft } from 'lucide-react';
import { getErrorMessage, isAbortError } from '../utils/errors';
import { useVenue } from '../hooks/useVenue';

const safeFixed = (value: number | null | undefined, digits = 2) => (value == null ? 'N/A' : value.toFixed(digits));
// Matches how the Account Balance card on Performance formats equity, so the
// same number doesn't read as two different number systems across pages.
const safeLocale = (value: number | null | undefined, digits = 2) =>
    value == null ? 'N/A' : value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });

const SummaryCard = ({ label, value, valueClass = 'text-gray-200', icon, sub }: {
    label: string;
    value: string;
    valueClass?: string;
    icon: ReactNode;
    sub?: string;
}) => (
    <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
        <div className="flex items-center gap-1.5 text-gray-500 text-xs mb-2">
            {icon}
            {label}
        </div>
        <div className={`text-xl font-bold font-mono ${valueClass}`}>{value}</div>
        {sub && <div className="text-[11px] text-gray-600 mt-1">{sub}</div>}
    </div>
);

interface FlowRow {
    kind: 'deposit' | 'withdrawal';
    amount: string;
    asset: string;
    event_time: string;
}

const emptyFlowRow = (asset: string): FlowRow => ({ kind: 'deposit', amount: '', asset, event_time: '' });

/**
 * `<input type="datetime-local">` has no timezone of its own -- it is read and
 * written as the browser's local wall clock, same as `new Date(str)` on
 * submit. Slicing a UTC ISO string instead would display and resubmit two
 * different instants: every open-and-save round-trip would shift the stored
 * time by the local UTC offset, compounding on each edit.
 */
const toLocalInput = (iso: string) => {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '';
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
};

export const Capital = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);
    const venue = useVenue(connectionId);

    const [data, setData] = useState<CapitalPageData | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        setIsLoading(true);
        setError(null);
        try {
            const result = await getCapital(connection, signal);
            setData(result);
        } catch (err: unknown) {
            if (isAbortError(err)) return;
            setError(getErrorMessage(err, 'Failed to fetch capital data'));
        } finally {
            setIsLoading(false);
        }
    }, [connection]);

    useEffect(() => {
        const controller = new AbortController();
        fetchData(controller.signal);
        return () => controller.abort();
    }, [fetchData]);

    const currency = data?.account_capital?.basis?.currency ?? venue.unit;
    const account = data?.account_capital ?? null;
    const windows = data?.manual_cash_flow_windows ?? [];

    // All observed cash flows (venue-detected and manual), newest first. A
    // manual entry's event_id is namespaced "manual:<window id>:<index>" at
    // read time, which is what distinguishes it here without a server field.
    const entries: (CashFlowEntry & { source: 'auto' | 'manual' })[] = (account?.cashflows.entries ?? [])
        .map(entry => ({ ...entry, source: entry.event_id.startsWith('manual:') ? 'manual' as const : 'auto' as const }))
        .sort((a, b) => (a.event_time < b.event_time ? 1 : -1));

    const [isAdding, setIsAdding] = useState(false);
    const [editingId, setEditingId] = useState<number | null>(null);
    const [observedFrom, setObservedFrom] = useState('');
    const [observedTo, setObservedTo] = useState('');
    const [note, setNote] = useState('');
    const [flowRows, setFlowRows] = useState<FlowRow[]>([emptyFlowRow(currency)]);
    const [formError, setFormError] = useState<string | null>(null);
    const [isSubmitting, setIsSubmitting] = useState(false);

    const resetForm = () => {
        setIsAdding(false);
        setEditingId(null);
        setObservedFrom('');
        setObservedTo('');
        setNote('');
        setFlowRows([emptyFlowRow(currency)]);
        setFormError(null);
    };

    const startAdd = () => {
        resetForm();
        setIsAdding(true);
    };

    const startEdit = (window: ManualCashFlowWindow) => {
        setEditingId(window.id);
        setIsAdding(true);
        setObservedFrom(toLocalInput(window.observed_from));
        setObservedTo(toLocalInput(window.observed_to));
        setNote(window.note ?? '');
        setFlowRows(
            window.flows.length
                ? window.flows.map(f => ({ kind: f.kind, amount: String(f.amount), asset: f.asset, event_time: toLocalInput(f.event_time) }))
                : [emptyFlowRow(currency)],
        );
        setFormError(null);
    };

    const updateFlowRow = (index: number, patch: Partial<FlowRow>) => {
        setFlowRows(rows => rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
    };

    const removeFlowRow = (index: number) => {
        setFlowRows(rows => rows.filter((_, i) => i !== index));
    };

    const handleSubmit = async () => {
        if (!connection) return;
        if (!observedFrom || !observedTo) {
            setFormError('Start and end are required.');
            return;
        }
        // A row is "touched" once either field has something in it; touched
        // rows must be complete, or a half-filled row would otherwise be
        // dropped from submission with no indication it was ever there.
        const touchedRows = flowRows.filter(row => row.amount.trim() !== '' || row.event_time !== '');
        if (touchedRows.some(row => row.amount.trim() === '' || !row.event_time)) {
            setFormError('Each flow needs both an amount and a time, or leave it empty to skip it.');
            return;
        }
        const flows = touchedRows.map(row => ({
            kind: row.kind,
            amount: Number(row.amount),
            asset: row.asset.trim() || currency,
            event_time: new Date(row.event_time).toISOString(),
        }));
        if (flows.some(f => !Number.isFinite(f.amount) || f.amount <= 0)) {
            setFormError('Each flow needs a positive amount.');
            return;
        }
        setIsSubmitting(true);
        setFormError(null);
        try {
            const window = {
                observed_from: new Date(observedFrom).toISOString(),
                observed_to: new Date(observedTo).toISOString(),
                flows,
                note: note.trim() || undefined,
            };
            if (editingId != null) {
                await editManualCashFlowWindow(connection, editingId, window);
            } else {
                await addManualCashFlowWindow(connection, window);
            }
            resetForm();
            await fetchData();
        } catch (err: unknown) {
            setFormError(getErrorMessage(err, 'Failed to save the cash-flow window'));
        } finally {
            setIsSubmitting(false);
        }
    };

    const handleDelete = async (id: number) => {
        if (!connection) return;
        setIsSubmitting(true);
        try {
            await deleteManualCashFlowWindow(connection, id);
            if (editingId === id) resetForm();
            await fetchData();
        } catch (err: unknown) {
            setError(getErrorMessage(err, 'Failed to delete the cash-flow window'));
        } finally {
            setIsSubmitting(false);
        }
    };

    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }

    return (
        <div className="min-h-screen bg-surface-base text-white">
            <div className="max-w-7xl mx-auto p-6 space-y-6">
                <div className="flex items-center justify-between">
                    <div>
                        <Link
                            to={`/performance/${connection.id}`}
                            className="inline-flex items-center gap-1 text-xs text-gray-500 hover:text-gray-300 mb-1 transition-colors"
                        >
                            <ArrowLeft className="w-3 h-3" /> Performance
                        </Link>
                        <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
                            <Wallet className="w-6 h-6 text-blue-400" />
                            Capital
                        </h1>
                        <p className="text-sm text-gray-500 mt-0.5">{connection.name} &middot; {connection.url}</p>
                    </div>
                    <button
                        onClick={() => fetchData()}
                        disabled={isLoading}
                        className="p-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg transition-all hover:border-border-hover"
                    >
                        <RefreshCw className={`w-5 h-5 text-gray-400 ${isLoading ? 'animate-spin' : ''}`} />
                    </button>
                </div>

                {error && (
                    <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 text-red-400 text-sm">
                        {error}
                    </div>
                )}

                {isLoading && !data && (
                    <div className="text-center text-gray-500 py-20">Loading capital data...</div>
                )}

                {data && (
                    <>
                        <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
                            {account ? (
                                <>
                                    <p className="text-xs text-gray-400 mb-3">
                                        Account since {(account.metrics.return_from ?? account.metrics.from)?.slice(0, 10) ?? 'unavailable'}
                                        {' · '}Returns adjusted for deposits and withdrawals
                                    </p>
                                    <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                                        <SummaryCard label="Account equity" value={safeLocale(account.current_equity)}
                                            icon={<Wallet className="w-4 h-4" />} />
                                        <SummaryCard label="Account return"
                                            value={account.metrics.profit_on_baseline_pct == null ? 'N/A' : `${safeFixed(account.metrics.profit_on_baseline_pct)}%`}
                                            icon={<BarChart3 className="w-4 h-4" />} />
                                        <SummaryCard label="Account drawdown"
                                            value={account.equity_history.at(-1)?.drawdown_pct == null ? 'N/A' : `${safeFixed(account.equity_history.at(-1)?.drawdown_pct)}%`}
                                            icon={<TrendingDown className="w-4 h-4" />} />
                                        <SummaryCard label="Account max drawdown"
                                            sub={`Observed since ${account.metrics.drawdown_from?.slice(0, 10) ?? 'unavailable'}`}
                                            value={account.metrics.max_drawdown_pct == null ? 'N/A' : `${safeFixed(account.metrics.max_drawdown_pct)}%`}
                                            icon={<TrendingDown className="w-4 h-4" />} />
                                    </div>
                                    {account.cashflows.availability !== 'available' && (
                                        <p className="text-xs text-gray-500 mt-2">
                                            Returns unavailable until cash flow history is reconciled. Add a manual window below to close the gap.
                                        </p>
                                    )}
                                </>
                            ) : (
                                <p className="text-sm text-gray-500">No account capital has been observed for this connection yet.</p>
                            )}
                        </div>

                        <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
                            <h2 className="text-sm font-semibold text-gray-300 mb-3">Cash-Flow History</h2>
                            {entries.length === 0 ? (
                                <p className="text-sm text-gray-500">No deposits or withdrawals observed yet.</p>
                            ) : (
                                <div className="space-y-1.5 max-h-72 overflow-y-auto">
                                    {entries.map(entry => (
                                        <div key={entry.event_id} className="flex items-center justify-between text-sm py-1.5 border-b border-border-subtle/50 last:border-0">
                                            <div className="flex items-center gap-2 min-w-0">
                                                <span className={`text-[10px] px-1.5 py-0.5 rounded font-medium shrink-0 ${entry.source === 'manual' ? 'bg-violet-500/15 text-violet-400' : 'bg-blue-500/15 text-blue-400'}`}>
                                                    {entry.source}
                                                </span>
                                                <span className="text-gray-400 truncate">{entry.event_time.slice(0, 16).replace('T', ' ')}</span>
                                            </div>
                                            <span className={`font-mono font-medium ${entry.kind === 'deposit' ? 'text-green-400' : 'text-red-400'}`}>
                                                {entry.kind === 'deposit' ? '+' : '-'}{entry.amount.toFixed(2)} {entry.asset}
                                            </span>
                                        </div>
                                    ))}
                                </div>
                            )}
                        </div>

                        <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
                            <div className="flex items-center justify-between mb-3">
                                <div>
                                    <h2 className="text-sm font-semibold text-gray-300">Manual Cash-Flow Windows</h2>
                                    <p className="text-[11px] text-gray-600 mt-0.5">
                                        Record every deposit and withdrawal between two dates to close a gap the exchange never reported.
                                    </p>
                                </div>
                                {!isAdding && (
                                    <button
                                        onClick={startAdd}
                                        className="flex items-center gap-1.5 px-3 py-1.5 text-xs bg-blue-500/15 text-blue-400 rounded-lg hover:bg-blue-500/25 transition-all"
                                    >
                                        <Plus className="w-3.5 h-3.5" /> Add window
                                    </button>
                                )}
                            </div>

                            {windows.length === 0 && !isAdding && (
                                <p className="text-sm text-gray-500">No manual windows recorded.</p>
                            )}

                            <div className="space-y-2">
                                {windows.map(window => (
                                    <div key={window.id} className="bg-surface-elevated border border-border-subtle rounded-lg p-3">
                                        <div className="flex items-center justify-between gap-2">
                                            <div className="min-w-0">
                                                <div className="text-sm text-gray-200 truncate">
                                                    {window.observed_from.slice(0, 16).replace('T', ' ')} &rarr; {window.observed_to.slice(0, 16).replace('T', ' ')}
                                                </div>
                                                <div className="text-[11px] text-gray-600 mt-0.5">
                                                    {window.flows.length} flow{window.flows.length === 1 ? '' : 's'}
                                                    {window.note ? ` · ${window.note}` : ''}
                                                </div>
                                            </div>
                                            <div className="flex items-center gap-1 shrink-0">
                                                <button
                                                    onClick={() => startEdit(window)}
                                                    disabled={isSubmitting}
                                                    aria-label={`Edit window ${window.id}`}
                                                    className="p-1.5 text-gray-500 hover:text-blue-400 hover:bg-surface-overlay rounded-lg transition-all"
                                                >
                                                    <Pencil className="w-3.5 h-3.5" />
                                                </button>
                                                <button
                                                    onClick={() => handleDelete(window.id)}
                                                    disabled={isSubmitting}
                                                    aria-label={`Delete window ${window.id}`}
                                                    className="p-1.5 text-gray-500 hover:text-red-400 hover:bg-surface-overlay rounded-lg transition-all"
                                                >
                                                    <Trash2 className="w-3.5 h-3.5" />
                                                </button>
                                            </div>
                                        </div>
                                    </div>
                                ))}
                            </div>

                            {isAdding && (
                                <div className="mt-3 bg-surface-elevated border border-border-subtle rounded-lg p-4 space-y-3">
                                    <div className="flex items-center justify-between">
                                        <h3 className="text-xs font-semibold text-gray-300">{editingId != null ? 'Edit window' : 'New window'}</h3>
                                        <button onClick={resetForm} className="text-gray-500 hover:text-white p-1 rounded hover:bg-surface-overlay">
                                            <X className="w-3.5 h-3.5" />
                                        </button>
                                    </div>
                                    <div className="grid grid-cols-2 gap-3">
                                        <div>
                                            <label htmlFor="cf-observed-from" className="block text-xs text-gray-500 mb-1.5 font-medium">From</label>
                                            <input
                                                id="cf-observed-from"
                                                type="datetime-local"
                                                value={observedFrom}
                                                onChange={e => setObservedFrom(e.target.value)}
                                                className="w-full bg-surface border border-border-subtle rounded-lg px-2.5 py-1.5 text-sm text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                            />
                                        </div>
                                        <div>
                                            <label htmlFor="cf-observed-to" className="block text-xs text-gray-500 mb-1.5 font-medium">To</label>
                                            <input
                                                id="cf-observed-to"
                                                type="datetime-local"
                                                value={observedTo}
                                                onChange={e => setObservedTo(e.target.value)}
                                                className="w-full bg-surface border border-border-subtle rounded-lg px-2.5 py-1.5 text-sm text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                            />
                                        </div>
                                    </div>
                                    <div>
                                        <label htmlFor="cf-note" className="block text-xs text-gray-500 mb-1.5 font-medium">Note (optional)</label>
                                        <input
                                            id="cf-note"
                                            value={note}
                                            onChange={e => setNote(e.target.value)}
                                            placeholder="e.g. reconciled from exchange statement"
                                            className="w-full bg-surface border border-border-subtle rounded-lg px-2.5 py-1.5 text-sm text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                        />
                                    </div>
                                    <div>
                                        <div className="flex items-center justify-between mb-1.5">
                                            <label className="block text-xs text-gray-500 font-medium">Flows in this window</label>
                                            <button
                                                onClick={() => setFlowRows(rows => [...rows, emptyFlowRow(currency)])}
                                                className="text-xs text-blue-400 hover:text-blue-300"
                                            >
                                                + Add flow
                                            </button>
                                        </div>
                                        <div className="space-y-2">
                                            {flowRows.map((row, index) => (
                                                <div key={index} className="flex items-center gap-2">
                                                    <select
                                                        aria-label={`Flow ${index + 1} kind`}
                                                        value={row.kind}
                                                        onChange={e => updateFlowRow(index, { kind: e.target.value as FlowRow['kind'] })}
                                                        className="bg-surface border border-border-subtle rounded-lg px-2 py-1.5 text-xs text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                                    >
                                                        <option value="deposit">Deposit</option>
                                                        <option value="withdrawal">Withdrawal</option>
                                                    </select>
                                                    <input
                                                        aria-label={`Flow ${index + 1} amount`}
                                                        type="number"
                                                        step="any"
                                                        placeholder="Amount"
                                                        value={row.amount}
                                                        onChange={e => updateFlowRow(index, { amount: e.target.value })}
                                                        className="w-24 bg-surface border border-border-subtle rounded-lg px-2 py-1.5 text-xs text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                                    />
                                                    <input
                                                        aria-label={`Flow ${index + 1} asset`}
                                                        value={row.asset}
                                                        onChange={e => updateFlowRow(index, { asset: e.target.value })}
                                                        className="w-20 bg-surface border border-border-subtle rounded-lg px-2 py-1.5 text-xs text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                                    />
                                                    <input
                                                        aria-label={`Flow ${index + 1} time`}
                                                        type="datetime-local"
                                                        value={row.event_time}
                                                        onChange={e => updateFlowRow(index, { event_time: e.target.value })}
                                                        className="flex-1 bg-surface border border-border-subtle rounded-lg px-2 py-1.5 text-xs text-white focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all"
                                                    />
                                                    {flowRows.length > 1 && (
                                                        <button onClick={() => removeFlowRow(index)} className="text-gray-500 hover:text-red-400 p-1">
                                                            <X className="w-3.5 h-3.5" />
                                                        </button>
                                                    )}
                                                </div>
                                            ))}
                                        </div>
                                        <p className="text-[11px] text-gray-600 mt-1.5">
                                            Leave the flows empty to record that nothing happened in this window.
                                        </p>
                                    </div>
                                    {formError && <p className="text-xs text-red-400">{formError}</p>}
                                    <div className="flex justify-end gap-2">
                                        <button
                                            onClick={resetForm}
                                            className="px-3 py-1.5 text-xs text-gray-400 hover:text-white rounded-lg transition-all"
                                        >
                                            Cancel
                                        </button>
                                        <button
                                            onClick={handleSubmit}
                                            disabled={isSubmitting}
                                            className="px-3 py-1.5 text-xs bg-blue-500/20 text-blue-400 border border-blue-500/30 rounded-lg hover:bg-blue-500/30 transition-all disabled:opacity-50"
                                        >
                                            {isSubmitting ? 'Saving...' : editingId != null ? 'Save changes' : 'Add window'}
                                        </button>
                                    </div>
                                </div>
                            )}
                        </div>
                    </>
                )}
            </div>
        </div>
    );
};
