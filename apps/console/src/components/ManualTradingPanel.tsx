import { useState } from 'react';
import type { Position } from '../types';
import { CommandFailure } from './CommandFailure';

interface ManualTradingPanelProps {
    currentPosition: Position | null;
    currentPrice: number | null;
    /** Each resolves to whether the order went through; the fields are cleared only then. */
    onManualEntry: (side: 'long' | 'short', stakeAmount?: number, leverage?: number) => Promise<boolean>;
    onManualAdd: (stakeAmount: number) => Promise<boolean>;
    onManualReduce: (amount: number) => Promise<boolean>;
    /** Why the last order failed, if it did. */
    failure?: string | null;
}

export const ManualTradingPanel = ({
    currentPosition,
    currentPrice,
    onManualEntry,
    onManualAdd,
    onManualReduce,
    failure = null,
}: ManualTradingPanelProps) => {
    const [stakeAmount, setStakeAmount] = useState('');
    const [leverage, setLeverage] = useState('');
    const [dcaAmount, setDcaAmount] = useState('');
    const [reduceAmount, setReduceAmount] = useState('');
    const [loading, setLoading] = useState(false);

    const handleEntry = async (side: 'long' | 'short') => {
        if (loading) return;
        setLoading(true);
        try {
            const ok = await onManualEntry(
                side,
                stakeAmount ? Number(stakeAmount) : undefined,
                leverage ? Number(leverage) : undefined,
            );
            if (ok) {
                setStakeAmount('');
                setLeverage('');
            }
        } catch (err) {
            console.error('Manual entry failed:', err);
        } finally {
            setLoading(false);
        }
    };

    const handleAdd = async () => {
        const amt = Number(dcaAmount);
        if (!amt || amt <= 0 || loading) return;
        setLoading(true);
        try {
            if (await onManualAdd(amt)) setDcaAmount('');
        } catch (err) {
            console.error('Manual DCA failed:', err);
        } finally {
            setLoading(false);
        }
    };

    const handleReduce = async () => {
        const amt = Number(reduceAmount);
        if (!amt || amt <= 0 || loading) return;
        setLoading(true);
        try {
            if (await onManualReduce(amt)) setReduceAmount('');
        } catch (err) {
            console.error('Manual reduce failed:', err);
        } finally {
            setLoading(false);
        }
    };

    const fillReducePercent = (percent: number) => {
        if (!currentPosition) return;
        const qty = currentPosition.amount * (percent / 100);
        setReduceAmount(String(qty));
    };

    // --- No position: Entry mode ---
    if (!currentPosition) {
        return (
            <div className="px-4 py-2.5 border-b border-border-subtle bg-surface-elevated">
                <div className="flex items-center gap-4">
                    <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider shrink-0">Manual Trade</span>
                    {currentPrice && (
                        <span className="text-xs text-gray-500 font-mono shrink-0">{currentPrice}</span>
                    )}
                    <input
                        type="number"
                        step="any"
                        placeholder="Stake (default)"
                        value={stakeAmount}
                        onChange={e => setStakeAmount(e.target.value)}
                        className="w-28 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
                        disabled={loading}
                    />
                    <input
                        type="number"
                        step="any"
                        placeholder="Lev (default)"
                        value={leverage}
                        onChange={e => setLeverage(e.target.value)}
                        className="w-24 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
                        disabled={loading}
                    />
                    <button
                        onClick={() => handleEntry('long')}
                        disabled={loading}
                        className="px-4 py-1 bg-green-600 hover:bg-green-500 disabled:bg-green-900/30 disabled:text-green-800 text-white text-xs font-semibold rounded transition-all"
                    >
                        {loading ? '...' : 'LONG'}
                    </button>
                    <button
                        onClick={() => handleEntry('short')}
                        disabled={loading}
                        className="px-4 py-1 bg-red-600 hover:bg-red-500 disabled:bg-red-900/30 disabled:text-red-800 text-white text-xs font-semibold rounded transition-all"
                    >
                        {loading ? '...' : 'SHORT'}
                    </button>
                </div>
                <CommandFailure message={failure} className="mt-1" />
            </div>
        );
    }

    // --- Position exists: Info + DCA/Exit on one line ---
    const pnlColor = currentPosition.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400';
    const sideColor = currentPosition.side === 'LONG' ? 'text-green-400' : 'text-red-400';
    const posStake = (currentPosition.amount * currentPosition.entry_price) / currentPosition.leverage;

    return (
        <div className="px-4 py-2 border-b border-border-subtle bg-surface-elevated space-y-1.5">
            {/* Row 1: Position Info */}
            <div className="flex items-center gap-2">
                <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Manual Trade</span>
                <span className={`text-xs font-semibold ${sideColor}`}>{currentPosition.side}</span>
                <span className="text-[10px] text-gray-500 font-mono">{posStake.toFixed(2)} USDT</span>
                <span className="text-[10px] text-gray-600">&middot;</span>
                <span className="text-[10px] text-gray-500 font-mono">{currentPosition.amount} qty</span>
                <span className="text-[10px] text-gray-600">&middot;</span>
                <span className={`text-[10px] font-mono ${pnlColor}`}>
                    {currentPosition.unrealized_pnl >= 0 ? '+' : ''}{currentPosition.unrealized_pnl.toFixed(2)} ({currentPosition.unrealized_pnl_pct.toFixed(2)}%)
                </span>
            </div>
            {/* Row 2: DCA + Exit on one line */}
            <div className="flex items-center gap-3">
                {/* DCA */}
                <div className="flex items-center gap-1.5">
                    <span className="text-[10px] text-gray-500 uppercase font-semibold w-7">DCA</span>
                    <input
                        type="number"
                        step="any"
                        placeholder="USDT"
                        value={dcaAmount}
                        onChange={e => setDcaAmount(e.target.value)}
                        className="w-24 px-2 py-1 bg-surface-overlay border border-border-subtle rounded text-xs text-white placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
                        disabled={loading}
                    />
                    <button
                        onClick={handleAdd}
                        disabled={!dcaAmount || Number(dcaAmount) <= 0 || loading}
                        className="px-2.5 py-1 bg-blue-600 hover:bg-blue-500 disabled:bg-blue-900/30 disabled:text-blue-800 text-white text-xs font-semibold rounded transition-all"
                    >
                        {loading ? '...' : 'Add'}
                    </button>
                </div>

                <div className="h-4 w-px bg-border-subtle shrink-0" />

                {/* Exit */}
                <div className="flex items-center gap-1.5">
                    <span className="text-[10px] text-gray-500 uppercase font-semibold w-7">Exit</span>
                    {[10, 25, 50, 75, 100].map(pct => (
                        <button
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
                        onClick={handleReduce}
                        disabled={!reduceAmount || Number(reduceAmount) <= 0 || loading}
                        className="px-2.5 py-1 bg-red-500/15 hover:bg-red-500/25 disabled:bg-red-900/10 disabled:text-red-800 text-red-400 text-xs font-semibold rounded transition-all border border-red-500/20 hover:border-red-500/40 disabled:border-red-900/20"
                    >
                        {loading ? '...' : 'Reduce'}
                    </button>
                </div>
            </div>
            <CommandFailure message={failure} />
        </div>
    );
};
