interface MddGaugeProps {
    currentMdd: number | null;               // e.g. -16.8 (%, negative)
    defensiveTrigger: number | null;  // e.g. 10 (%, positive). null if disabled
    cbTrigger: number | null;         // e.g. 20 (%, positive). null if disabled
}

export const MddGauge = ({ currentMdd, defensiveTrigger, cbTrigger }: MddGaugeProps) => {
    // 양쪽 다 없으면 숨김
    if (currentMdd === null || (defensiveTrigger === null && cbTrigger === null)) return null;

    const absMdd = Math.abs(currentMdd);
    const maxTrigger = Math.max(defensiveTrigger ?? 0, cbTrigger ?? 0);
    const maxRange = Math.max(maxTrigger * 1.5, 30); // CB 이후 여유 공간

    const pct = (val: number) => Math.min((val / maxRange) * 100, 100);
    const fillPct = pct(absMdd);
    const defPct = defensiveTrigger ? pct(defensiveTrigger) : null;
    const cbPct = cbTrigger ? pct(cbTrigger) : null;

    // 현재 상태 판단
    const isBlocked = cbTrigger && absMdd >= cbTrigger;
    const isDefensive = !isBlocked && defensiveTrigger && absMdd >= defensiveTrigger;

    return (
        <div className="w-full mt-3">
            {/* Gauge bar */}
            <div className="relative h-2.5 rounded-full overflow-visible bg-gray-800">
                {/* Zone backgrounds */}
                {defensiveTrigger && (
                    <div
                        className="absolute h-full bg-green-500/12 rounded-l-full"
                        style={{ left: 0, width: `${defPct}%` }}
                    />
                )}
                {defensiveTrigger && cbTrigger && (
                    <div
                        className="absolute h-full bg-yellow-500/12"
                        style={{ left: `${defPct}%`, width: `${cbPct! - defPct!}%` }}
                    />
                )}
                {cbTrigger && (
                    <div
                        className="absolute h-full bg-red-500/12 rounded-r-full"
                        style={{ left: `${cbPct}%`, width: `${100 - cbPct!}%` }}
                    />
                )}
                {!defensiveTrigger && cbTrigger && (
                    <div
                        className="absolute h-full bg-green-500/12 rounded-l-full"
                        style={{ left: 0, width: `${cbPct}%` }}
                    />
                )}

                {/* Filled bar */}
                <div
                    className="absolute h-full rounded-full transition-all duration-500"
                    style={{
                        width: `${fillPct}%`,
                        background: isBlocked
                            ? 'linear-gradient(to right, #22c55e 0%, #22c55e ' + (defPct ?? cbPct!) + '%, #eab308 ' + (defPct ?? cbPct!) + '%, #eab308 ' + cbPct! + '%, #ef4444 ' + cbPct! + '%, #ef4444 100%)'
                            : isDefensive
                            ? `linear-gradient(to right, #22c55e 0%, #22c55e ${(defPct! / fillPct) * 100}%, #eab308 ${(defPct! / fillPct) * 100}%, #eab308 100%)`
                            : '#22c55e',
                    }}
                />

                {/* Threshold markers */}
                {defPct != null && (
                    <div
                        className="absolute top-[-2px] h-[14px] border-l-[1.5px] border-dashed border-yellow-500/50"
                        style={{ left: `${defPct}%` }}
                    />
                )}
                {cbPct != null && (
                    <div
                        className="absolute top-[-2px] h-[14px] border-l-[1.5px] border-dashed border-red-500/50"
                        style={{ left: `${cbPct}%` }}
                    />
                )}
            </div>

            {/* Labels */}
            <div className="relative h-4 mt-1 text-[10px] font-mono text-gray-500">
                <span className="absolute left-0">0%</span>
                {defPct != null && (
                    <span className="absolute text-yellow-500" style={{ left: `${defPct}%`, transform: 'translateX(-50%)' }}>
                        -{defensiveTrigger}%
                    </span>
                )}
                {cbPct != null && (
                    <span className="absolute text-red-500" style={{ left: `${cbPct}%`, transform: 'translateX(-50%)' }}>
                        -{cbTrigger}%
                    </span>
                )}
                <span className="absolute right-0">-{maxRange.toFixed(0)}%</span>
            </div>
        </div>
    );
};
