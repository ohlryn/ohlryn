import { useMemo } from 'react';
import type { Position, AccountBalance } from '../types';

const COLORS = [
    '#3B82F6', '#10B981', '#F59E0B', '#EF4444',
    '#8B5CF6', '#06B6D4', '#F97316', '#84CC16',
    '#EC4899', '#14B8A6', '#A855F7', '#78716C',
];

interface Props {
    positions: Position[];
    accountBalance?: AccountBalance | null;
}

interface Slice {
    label: string;
    value: number;
    percent: number;
    color: string;
}

function formatValue(val: number): string {
    if (val >= 1_000_000) return `$${(val / 1_000_000).toFixed(1)}M`;
    if (val >= 1_000) return `$${(val / 1_000).toFixed(1)}k`;
    return `$${val.toFixed(0)}`;
}

export const PositionAllocationChart = ({ positions, accountBalance }: Props) => {
    const slices = useMemo((): Slice[] => {
        if (positions.length === 0) return [];

        const posSlices = positions.map((pos, i) => {
            const margin = Math.abs(pos.amount * pos.entry_price) / pos.leverage;
            const label = pos.pair.replace('/USDT:USDT', '').replace('/USDT', '');
            return { label, value: margin, percent: 0, color: COLORS[i % COLORS.length] };
        });

        const totalUsed = posSlices.reduce((sum, s) => sum + s.value, 0);
        if (totalUsed === 0) return [];

        const totalEquity = accountBalance?.total_equity;

        if (totalEquity && totalEquity > totalUsed) {
            const free = totalEquity - totalUsed;
            return [
                ...posSlices.map(s => ({ ...s, percent: (s.value / totalEquity) * 100 })),
                { label: 'Available', value: free, percent: (free / totalEquity) * 100, color: '#374151' },
            ];
        }

        return posSlices.map(s => ({ ...s, percent: (s.value / totalUsed) * 100 }));
    }, [positions, accountBalance]);

    if (slices.length === 0) return null;

    const size = 140;
    const cx = size / 2;
    const cy = size / 2;
    const radius = 48;
    const strokeWidth = 24;
    const circumference = 2 * Math.PI * radius;

    return (
        <div className="flex flex-col items-center gap-2 px-4 py-3 shrink-0 border-l border-border-subtle w-[200px]">
            <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`}>
                {/* Background ring */}
                <circle cx={cx} cy={cy} r={radius} fill="none" stroke="#1F2937" strokeWidth={strokeWidth} />

                {slices.map((slice, i) => {
                    const len = (slice.percent / 100) * circumference;
                    const offset = -slices
                        .slice(0, i)
                        .reduce((sum, previous) => sum + (previous.percent / 100) * circumference, 0);
                    return (
                        <circle
                            key={i}
                            cx={cx}
                            cy={cy}
                            r={radius}
                            fill="none"
                            stroke={slice.color}
                            strokeWidth={strokeWidth}
                            strokeDasharray={`${len} ${circumference - len}`}
                            strokeDashoffset={offset}
                            transform={`rotate(-90 ${cx} ${cy})`}
                            className="transition-all duration-300"
                        />
                    );
                })}

                {/* Center text */}
                {accountBalance?.total_equity != null ? (
                    <>
                        <text x={cx} y={cy - 5} textAnchor="middle" fill="#9CA3AF" fontSize="9" fontFamily="monospace">Equity</text>
                        <text x={cx} y={cy + 9} textAnchor="middle" fill="white" fontSize="12" fontWeight="bold" fontFamily="monospace">
                            {formatValue(accountBalance.total_equity)}
                        </text>
                    </>
                ) : (
                    <text x={cx} y={cy + 4} textAnchor="middle" fill="#9CA3AF" fontSize="10">Allocation</text>
                )}
            </svg>

            {/* Legend */}
            <div className="flex flex-col gap-0.5 text-[11px] w-full">
                {slices.map((slice, i) => (
                    <div key={i} className="flex items-center gap-1.5">
                        <div className="w-2 h-2 rounded-sm shrink-0" style={{ backgroundColor: slice.color }} />
                        <span className="text-gray-400 truncate flex-1">{slice.label}</span>
                        <span className="text-gray-300 font-mono tabular-nums">{slice.value.toFixed(1)} ({slice.percent.toFixed(1)}%)</span>
                    </div>
                ))}
            </div>
        </div>
    );
};
