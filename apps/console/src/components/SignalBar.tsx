import type { SignalState } from '../types';

const when = (value: string | null | undefined) => (value ? new Date(value).toLocaleString('sv-SE', { hour12: false }).slice(5, 16) : '—');

const RESULT: Record<string, [string, string]> = {
    filled: ['Filled', 'bg-green-500/10 text-green-400 border-green-500/20'],
    working: ['Working', 'bg-blue-500/10 text-blue-300 border-blue-500/20'],
    rejected: ['Rejected', 'bg-red-500/10 text-red-400 border-red-500/20'],
    expired: ['Expired', 'bg-surface-overlay text-gray-400 border-border-subtle'],
    held: ['Held', 'bg-amber-500/10 text-amber-400 border-amber-500/25'],
    not_sent: ['Not sent yet', 'bg-surface-overlay text-gray-400 border-border-subtle'],
    already_in_position: ['Already in position', 'bg-surface-overlay text-gray-400 border-border-subtle'],
    no_order: ['No order', 'bg-surface-overlay text-gray-400 border-border-subtle'],
    none: ['No entry signal', 'bg-surface-overlay text-gray-500 border-border-subtle'],
};

const HELD: Record<string, string> = {
    entry_block: 'skipped: entry block',
    position_mismatch: 'held: the account does not match the book',
    account_not_reconciled: 'held: the account is not reconciled yet',
    unowned_conditional_order: 'held: an order on the venue belongs to no one',
    paused: 'held: the bot is paused',
    safety_limit: 'held: a safety limit is reached',
    order_gate: 'held: the order gate refused it',
    operator_close_in_progress: 'held: an operator close is in progress',
};

/** What the strategy last decided on this symbol, what came of it, and when it decides next. */
export const SignalBar = ({ signal, timeframe }: { signal: SignalState | null | undefined; timeframe: string }) => {
    if (!signal) return null;
    const [label, tone] = RESULT[signal.result ?? 'none'] ?? [signal.result ?? '—', RESULT.none[1]];
    const blocked = signal.result === 'held' && signal.reason === 'entry_block';
    return (
        <div className="px-4 py-2 border-b border-border-subtle bg-surface flex items-center gap-3 flex-wrap text-xs" aria-label="Last signal">
            <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-wider">Signal</span>
            {signal.state === 'unknown' ? (
                <span className="text-gray-500">not seen since the bot started — the next closed {timeframe} candle shows it</span>
            ) : (
                <>
                    <span className="text-gray-500">last closed {timeframe} <span className="font-mono text-gray-300">{when(signal.closed_at)}</span></span>
                    {signal.decision
                        ? <span className={`font-semibold ${signal.decision === 'long' ? 'text-green-400' : 'text-red-400'}`}>{signal.decision === 'long' ? '▲ LONG' : '▼ SHORT'}</span>
                        : <span className="text-gray-500">—</span>}
                    <span className={`px-1.5 py-0.5 rounded border ${blocked ? 'bg-orange-500/15 text-orange-300 border-orange-500/25' : tone}`}>{blocked ? 'Skipped · entry block' : label}</span>
                    {signal.reason && !blocked && <span className="text-gray-500">{HELD[signal.reason] ?? signal.reason}</span>}
                    {signal.plan && (
                        <span className="px-1.5 py-0.5 rounded border border-blue-500/25 bg-blue-500/10 text-blue-300 font-mono">
                            {signal.plan.side.toUpperCase()} {signal.plan.order_type} {signal.plan.price} until {when(signal.plan.valid_until)}
                        </span>
                    )}
                </>
            )}
            {signal.next_decision_at && <span className="ml-auto text-gray-600">next decision <span className="font-mono text-gray-400">{when(signal.next_decision_at)}</span></span>}
        </div>
    );
};
