import type { RiskStatus } from '../types';

interface RiskBadgeProps {
    status: RiskStatus | null | undefined;
    size?: 'sm' | 'md';
}

export const RiskBadge = ({ status, size = 'sm' }: RiskBadgeProps) => {
    const isSm = size === 'sm';
    const baseClass = isSm
        ? 'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-semibold border'
        : 'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-semibold border';

    if (!status) {
        return (
            <span className={`${baseClass} bg-gray-500/10 text-gray-500 border-gray-500/20`}>
                Unavailable
            </span>
        );
    }

    if (status.reconcile_status === 'halted') {
        const tooltipText = `Reconcile halted | Residual: ${status.ensemble_residual ?? 'n/a'}`;
        return (
            <span
                className={`${baseClass} bg-red-500/15 text-red-400 border-red-500/25 cursor-default`}
                title={tooltipText}
            >
                {!isSm && <span className="w-1.5 h-1.5 rounded-full bg-red-400 animate-pulse" />}
                Reconcile Halt
            </span>
        );
    }

    if (status.reconcile_status === 'residual') {
        const tooltipText = `Unattributed residual: ${status.ensemble_residual ?? 'n/a'}`;
        return (
            <span
                className={`${baseClass} bg-yellow-500/15 text-yellow-400 border-yellow-500/25 cursor-default`}
                title={tooltipText}
            >
                {!isSm && <span className="w-1.5 h-1.5 rounded-full bg-yellow-400" />}
                Residual
            </span>
        );
    }

    if (status.state === 'disabled') {
        return <span className={`${baseClass} bg-gray-500/10 text-gray-500 border-gray-500/20`}>Disabled</span>;
    }

    if (status.state === 'unavailable' || status.drawdown_pct === null || status.scale === null) {
        return <span className={`${baseClass} bg-gray-500/10 text-gray-500 border-gray-500/20`}>Unavailable</span>;
    }

    if (!status.has_reference) {
        return (
            <span className={`${baseClass} bg-gray-500/10 text-gray-500 border-gray-500/20`}>
                No Ref
            </span>
        );
    }

    const mddPct = status.drawdown_pct.toFixed(1);

    if (status.state === 'blocked') {
        const tooltipText = `MDD: ${mddPct}% | Scale: ${status.scale}x | Missed: ${status.missed_trade_count}`;
        return (
            <span
                className={`${baseClass} bg-red-500/15 text-red-400 border-red-500/25 cursor-default`}
                title={tooltipText}
            >
                {!isSm && <span className="w-1.5 h-1.5 rounded-full bg-red-400 animate-pulse" />}
                CB Blocked
            </span>
        );
    }

    if (status.state === 'defensive') {
        const tooltipText = `MDD: ${mddPct}% | Scale: ${status.scale}x | Defensive: ${status.defensive_trade_count}`;
        return (
            <span
                className={`${baseClass} bg-yellow-500/15 text-yellow-400 border-yellow-500/25 cursor-default`}
                title={tooltipText}
            >
                {!isSm && <span className="w-1.5 h-1.5 rounded-full bg-yellow-400" />}
                Defensive {status.scale}x
            </span>
        );
    }

    // normal
    const tooltipText = `MDD: ${mddPct}% | Scale: ${status.scale}x`;
    return (
        <span
            className={`${baseClass} bg-green-500/15 text-green-400 border-green-500/25 cursor-default`}
            title={tooltipText}
        >
            {!isSm && <span className="w-1.5 h-1.5 rounded-full bg-green-400" />}
            Normal
        </span>
    );
};
