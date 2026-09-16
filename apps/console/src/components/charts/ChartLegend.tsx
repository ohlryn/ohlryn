import type { ReferenceMode } from '../TradingChart';

interface ChartLegendProps {
    referenceMode: ReferenceMode;
}

const LegendItem = ({ color, shape, label }: { color: string; shape: 'arrow' | 'diamond' | 'circle'; label: string }) => (
    <div className="flex items-center gap-1.5">
        {shape === 'arrow' && <span style={{ color, fontSize: '10px' }}>▲</span>}
        {shape === 'diamond' && <span style={{ color, fontSize: '10px' }}>◆</span>}
        {shape === 'circle' && <span className="w-2 h-2 rounded-full" style={{ backgroundColor: color }} />}
        <span className="text-gray-400">{label}</span>
    </div>
);

export const ChartLegend = ({ referenceMode }: ChartLegendProps) => {
    if (referenceMode === 'none') return null;

    return (
        <div className="absolute top-[72px] right-[70px] z-10 bg-surface/80 backdrop-blur-sm border border-border-subtle rounded-lg px-3 py-2 text-[10px] space-y-0.5">
            <LegendItem color="#26a69a" shape="arrow" label="Live Long" />
            <LegendItem color="#ef5350" shape="arrow" label="Live Short" />
            <LegendItem color="#26a69a" shape="diamond" label="Live Def" />
            <div className="border-t border-border-subtle my-1" />
            <LegendItem color="#81c8be" shape="arrow" label="BT Long" />
            <LegendItem color="#f5a0a0" shape="arrow" label="BT Short" />
            <LegendItem color="#81c8be" shape="diamond" label="BT Def" />
            <LegendItem color="#9ca3af" shape="circle" label="BT Blocked" />
        </div>
    );
};
