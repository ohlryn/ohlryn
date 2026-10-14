/** Who sent the order: the operator from a screen, or the strategy's own signal. */
export const OriginChip = ({ origin }: { origin: 'operator' | 'signal' | null | undefined }) => {
    if (origin === 'operator') {
        return <span className="text-[10px] px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-300 border border-violet-500/25" title="Sent by the operator in the strategy's name">Operator</span>;
    }
    if (origin === 'signal') {
        return <span className="text-[10px] px-1.5 py-0.5 rounded bg-surface-overlay text-gray-400 border border-border-subtle">Signal</span>;
    }
    return <span className="text-gray-600">-</span>;
};
