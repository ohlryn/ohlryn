import { useState, type ReactNode } from 'react';
import { Ban, Lock } from 'lucide-react';
import type { Position } from '../types';
import { CommandFailure } from './CommandFailure';
import { DEFAULT_VENUE, type Venue } from '../utils/venue';
import { costEstimated, COST_ESTIMATED_LABEL, COST_ESTIMATED_TITLE, hasPnl, PNL_MISMATCH_LABEL, PNL_MISMATCH_TITLE } from '../utils/positionPnl';

interface StrategyOrderPanelProps {
    venue?: Venue;
    strategyId: string;
    pair: string;
    currentPosition: Position | null;
    currentPrice: number | null;
    /** The leverage the strategy runs this symbol at; an operator order cannot choose another. */
    leverage: number | null;
    /** What the strategy's last closed candle decided, to warn before going against it. */
    lastDecision: 'long' | 'short' | null;
    /** A block holds back the strategy's own entries here. */
    strategyBlocked: boolean;
    /** A block covers operator entries here too. */
    operatorBlocked: boolean;
    /** Each resolves to whether the order went through; the fields are cleared only then. */
    onManualEntry: (side: 'long' | 'short', stakeAmount?: number) => Promise<boolean>;
    onManualAdd: (stakeAmount: number) => Promise<boolean>;
    onManualReduce: (amount: number) => Promise<boolean>;
    onClose: () => Promise<boolean>;
    onBlock: () => void;
    /** Why the last order failed, if it did. */
    failure?: string | null;
}

/**
 * An order the operator sends in the strategy's name: the position stays the
 * strategy's, its signals manage the exit, and the trade is marked Operator.
 * Every order is confirmed before it goes.
 */
export const StrategyOrderPanel = ({
    venue = DEFAULT_VENUE,
    strategyId,
    pair,
    currentPosition,
    currentPrice,
    leverage,
    lastDecision,
    strategyBlocked,
    operatorBlocked,
    onManualEntry,
    onManualAdd,
    onManualReduce,
    onClose,
    onBlock,
    failure = null,
}: StrategyOrderPanelProps) => {
    // A cash account has no leverage to name and cannot sell what it does not hold.
    const { unit, cashAccount } = venue;
    const [stakeAmount, setStakeAmount] = useState('');
    const [dcaAmount, setDcaAmount] = useState('');
    const [reduceAmount, setReduceAmount] = useState('');
    const [loading, setLoading] = useState(false);
    const [pending, setPending] = useState<{ body: ReactNode; label: string; run: () => Promise<boolean>; clear: () => void } | null>(null);

    const ask = (body: ReactNode, label: string, run: () => Promise<boolean>, clear: () => void) => setPending({ body, label, run, clear });

    const confirm = async () => {
        if (!pending || loading) return;
        const { run, clear } = pending;
        setPending(null);
        setLoading(true);
        try {
            if (await run()) clear();
        } catch (err) {
            console.error('Strategy order failed:', err);
        } finally {
            setLoading(false);
        }
    };

    const strategy = <span className="font-mono text-blue-300">{strategyId}</span>;
    const lev = leverage == null || cashAccount ? null : `${leverage}x`;

    const entry = (side: 'long' | 'short') => {
        const stake = stakeAmount ? Number(stakeAmount) : undefined;
        ask(
            <>
                <b className={side === 'long' ? 'text-green-400' : 'text-red-400'}>{side.toUpperCase()}</b> {pair} for {strategy} · stake {stake ?? 'strategy default'}{lev ? ` · ${lev}` : ''}
                {lastDecision && lastDecision !== side && <span className="text-amber-300"> · opposite of the last signal</span>}
            </>,
            'Place order',
            () => onManualEntry(side, stake),
            () => setStakeAmount(''),
        );
    };

    const add = () => {
        const amt = Number(dcaAmount);
        if (!amt || amt <= 0 || !currentPosition) return;
        ask(<>Add {amt}{unit ? ` ${unit}` : ''} to {strategy} {currentPosition.side} {pair}</>, 'Add', () => onManualAdd(amt), () => setDcaAmount(''));
    };

    const reduce = () => {
        const amt = Number(reduceAmount);
        if (!amt || amt <= 0 || !currentPosition) return;
        ask(<>Reduce {strategy} {pair} by {amt}{amt >= currentPosition.amount ? ' (closes it)' : ''}</>, 'Reduce', () => onManualReduce(amt), () => setReduceAmount(''));
    };

    const close = () => {
        if (!currentPosition) return;
        ask(<>Close {strategy} {currentPosition.side} {currentPosition.amount} {pair} at market</>, 'Close', onClose, () => setReduceAmount(''));
    };

    const fillReducePercent = (percent: number) => {
        if (!currentPosition) return;
        setReduceAmount(String(currentPosition.amount * (percent / 100)));
    };

    const header = <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider shrink-0">Strategy order <span className="normal-case font-normal text-gray-500">(operator)</span></span>;
    const blockButton = (
        <button type="button" onClick={onBlock} className="ml-auto flex items-center gap-1 px-2.5 py-1 text-xs rounded border border-orange-500/30 text-orange-300 hover:bg-orange-500/10">
            <Ban className="w-3 h-3" aria-hidden />Block entries…
        </button>
    );
    const confirmation = pending && (
        <div role="dialog" aria-label="Confirm" className="mt-2 flex items-center gap-3 rounded-lg border border-violet-500/40 bg-violet-500/10 px-3 py-2 text-xs text-gray-200">
            <span>{pending.body}</span>
            <button type="button" onClick={() => { void confirm(); }} className="px-3 py-1 rounded bg-blue-600 hover:bg-blue-500 text-white font-semibold">{pending.label}</button>
            <button type="button" onClick={() => setPending(null)} className="px-2 py-1 text-gray-400 hover:text-white">Cancel</button>
        </div>
    );
    const blockNote = operatorBlocked
        ? <div className="text-[11px] text-orange-300 mt-1.5">An active block also covers operator entries.</div>
        : strategyBlocked
            ? <div className="text-[11px] text-orange-300/80 mt-1.5">Strategy entries are blocked. Your order here is still allowed.</div>
            : null;

    // --- No position: Entry mode ---
    if (!currentPosition) {
        return (
            <div className="px-4 py-2.5 border-b border-border-subtle bg-surface-elevated">
                <div className="flex items-center gap-3 flex-wrap">
                    {header}
                    {currentPrice && <span className="text-xs text-gray-500 font-mono shrink-0">{currentPrice}</span>}
                    <input
                        type="number"
                        step="any"
                        placeholder="Stake (strategy default)"
                        value={stakeAmount}
                        onChange={e => setStakeAmount(e.target.value)}
                        className="w-44 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
                        disabled={loading}
                    />
                    {!cashAccount && (
                        <span className="flex items-center gap-1 px-2 py-1 rounded text-xs bg-amber-500/10 border border-amber-500/25 text-amber-400 font-mono" title="The strategy's leverage on this symbol; an operator order cannot choose another">
                            <Lock className="w-3 h-3" aria-hidden />{lev ?? 'strategy'}
                        </span>
                    )}
                    <button
                        type="button"
                        onClick={() => entry('long')}
                        disabled={loading || operatorBlocked}
                        className="px-4 py-1 bg-green-600 hover:bg-green-500 disabled:bg-green-900/30 disabled:text-green-800 text-white text-xs font-semibold rounded transition-all"
                    >
                        {loading ? '...' : 'LONG'}
                    </button>
                    {!cashAccount && (
                        <button
                            type="button"
                            onClick={() => entry('short')}
                            disabled={loading || operatorBlocked}
                            className="px-4 py-1 bg-red-600 hover:bg-red-500 disabled:bg-red-900/30 disabled:text-red-800 text-white text-xs font-semibold rounded transition-all"
                        >
                            {loading ? '...' : 'SHORT'}
                        </button>
                    )}
                    <span className="text-[10.5px] text-gray-500">Owned by {strategy}; its signals manage the exit.</span>
                    {blockButton}
                </div>
                {blockNote}
                {confirmation}
                <CommandFailure message={failure} className="mt-1" />
            </div>
        );
    }

    // --- Position exists: Info + DCA/Exit on one line ---
    const pnlColor = !hasPnl(currentPosition) ? 'text-amber-300' : currentPosition.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400';
    const sideColor = currentPosition.side === 'LONG' ? 'text-green-400' : 'text-red-400';
    const posStake = (currentPosition.amount * currentPosition.entry_price) / currentPosition.leverage;

    return (
        <div className="px-4 py-2 border-b border-border-subtle bg-surface-elevated space-y-1.5">
            <div className="flex items-center gap-2">
                {header}
                <span className={`text-xs font-semibold ${sideColor}`}>{currentPosition.side}</span>
                <span className="text-[10px] text-gray-500 font-mono">
                    {posStake.toFixed(2)}{unit ? ` ${unit}` : ''}{cashAccount ? '' : ` · ${currentPosition.leverage}x`}
                </span>
                <span className="text-[10px] text-gray-600">&middot;</span>
                <span className="text-[10px] text-gray-500 font-mono">{currentPosition.amount} qty</span>
                <span className="text-[10px] text-gray-600">&middot;</span>
                <span className={`text-[10px] font-mono ${pnlColor}`} title={hasPnl(currentPosition) ? undefined : PNL_MISMATCH_TITLE}>
                    {hasPnl(currentPosition)
                        ? `${currentPosition.unrealized_pnl >= 0 ? '+' : ''}${currentPosition.unrealized_pnl.toFixed(2)} (${currentPosition.unrealized_pnl_pct.toFixed(2)}%)`
                        : PNL_MISMATCH_LABEL}
                    {costEstimated(currentPosition) && (
                        <span className="ml-1 text-amber-300" title={COST_ESTIMATED_TITLE}>{COST_ESTIMATED_LABEL}</span>
                    )}
                </span>
                {blockButton}
            </div>
            <div className="flex items-center gap-3 flex-wrap">
                <div className="flex items-center gap-1.5">
                    <span className="text-[10px] text-gray-500 uppercase font-semibold w-7">DCA</span>
                    <input
                        type="number"
                        step="any"
                        placeholder={unit || 'Amount'}
                        value={dcaAmount}
                        onChange={e => setDcaAmount(e.target.value)}
                        className="w-24 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50 disabled:opacity-40"
                        disabled={loading || operatorBlocked}
                    />
                    <button
                        type="button"
                        onClick={add}
                        disabled={!dcaAmount || Number(dcaAmount) <= 0 || loading || operatorBlocked}
                        className="px-2.5 py-1 bg-blue-600 hover:bg-blue-500 disabled:bg-blue-900/30 disabled:text-blue-800 text-white text-xs font-semibold rounded transition-all"
                    >
                        {loading ? '...' : 'Add'}
                    </button>
                </div>

                <div className="h-4 w-px bg-border-subtle shrink-0" />

                <div className="flex items-center gap-1.5">
                    <span className="text-[10px] text-gray-500 uppercase font-semibold w-7">Exit</span>
                    {[10, 25, 50, 75, 100].map(pct => (
                        <button
                            type="button"
                            key={pct}
                            onClick={() => fillReducePercent(pct)}
                            className="px-1.5 py-1 bg-surface-overlay hover:bg-red-500/20 border border-border-subtle hover:border-red-500/40 text-gray-400 hover:text-red-400 text-[11px] rounded transition-all"
                        >
                            {pct}%
                        </button>
                    ))}
                    <input
                        type="number"
                        step="any"
                        placeholder="qty"
                        value={reduceAmount}
                        onChange={e => setReduceAmount(e.target.value)}
                        className="w-28 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
                        disabled={loading}
                    />
                    <button
                        type="button"
                        onClick={reduce}
                        disabled={!reduceAmount || Number(reduceAmount) <= 0 || loading}
                        className="px-2.5 py-1 bg-red-500/15 hover:bg-red-500/25 disabled:bg-red-900/10 disabled:text-red-800 text-red-400 text-xs font-semibold rounded transition-all border border-red-500/20 hover:border-red-500/40 disabled:border-red-900/20"
                    >
                        {loading ? '...' : 'Reduce'}
                    </button>
                    <button
                        type="button"
                        onClick={close}
                        disabled={loading}
                        className="px-3 py-1 bg-red-600 hover:bg-red-500 disabled:opacity-50 text-white text-xs font-semibold rounded"
                    >
                        Close
                    </button>
                </div>
            </div>
            <div className="text-[10.5px] text-gray-500">Reduce and close are never blocked.</div>
            {blockNote}
            {confirmation}
            <CommandFailure message={failure} />
        </div>
    );
};
