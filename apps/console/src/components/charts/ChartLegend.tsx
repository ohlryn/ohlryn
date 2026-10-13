import type { ReferenceMode } from '../TradingChart';

interface ChartLegendProps {
    referenceMode: ReferenceMode;
}

const LegendItem = ({ color, label }: { color: string; label: string }) => (
    <div className="flex items-center gap-1.5">
        <span style={{ color, fontSize: '10px' }}>▲</span>
        <span className="text-gray-400">{label}</span>
    </div>
);

export const ChartLegend = ({ referenceMode }: ChartLegendProps) => {
    if (referenceMode === 'none') return null;

    return (
        <div className="absolute top-[72px] right-[70px] z-10 bg-surface/80 backdrop-blur-sm border border-border-subtle rounded-lg px-3 py-2 text-[10px] space-y-0.5">
            <LegendItem color="#26a69a" label="Live Long" />
            <LegendItem color="#ef5350" label="Live Short" />
            <div className="border-t border-border-subtle my-1" />
            <LegendItem color="#81c8be" label="BT Long" />
            <LegendItem color="#f5a0a0" label="BT Short" />
        </div>
    );
};
