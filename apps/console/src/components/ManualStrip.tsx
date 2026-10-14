import { AlertTriangle, ArrowRight, HandCoins } from 'lucide-react';
import type { ManualSummary } from '../types';
import { useVenue } from '../hooks/useVenue';

const money = (value: number) => value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/**
 * The bot list's one line about the operator's own holdings on this account.
 * The holdings themselves live on the Manual screen it opens.
 */
export const ManualStrip = ({ summary, onOpen }: { summary: ManualSummary | null | undefined; onOpen: () => void }) => {
    const review = summary?.review ?? 0;
    const { unit } = useVenue();
    return (
        <button
            type="button"
            onClick={onOpen}
            className={`w-full text-left flex items-center gap-4 flex-wrap rounded-xl px-5 py-3 border transition-all ${
                review ? 'bg-amber-500/5 border-amber-500/25 hover:border-amber-500/50' : 'bg-violet-500/5 border-violet-500/20 hover:border-violet-500/40'
            }`}
        >
            <HandCoins className="w-4 h-4 text-violet-300" aria-hidden />
            <span className="text-sm font-semibold text-violet-200">Manual</span>
            <span className="text-xs text-gray-400 font-mono">
                {summary
                    ? `${summary.positions} positions · ${summary.orders} open orders · SL risk ${money(summary.sl_risk)}${unit ? ` ${unit}` : ''}`
                    : 'Your own positions on this account, outside every strategy'}
            </span>
            {review > 0 && (
                <span className="text-xs text-amber-400 flex items-center gap-1">
                    <AlertTriangle className="w-3.5 h-3.5" aria-hidden />{review} needs review
                </span>
            )}
            <span className="ml-auto text-xs text-gray-500 flex items-center gap-1">
                Open <ArrowRight className="w-3.5 h-3.5" aria-hidden />
            </span>
        </button>
    );
};
