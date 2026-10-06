import { useEffect, useRef } from 'react';
import type { TradeHistory, RiskReferenceTrade } from '../types';
import { format } from 'date-fns';
import { formatSlippage } from '../utils/slippage';

type TradePopoverData =
    | { type: 'live'; trade: TradeHistory }
    | { type: 'bt'; trade: RiskReferenceTrade };

interface TradePopoverProps {
    data: TradePopoverData;
    x: number;
    y: number;
    onClose: () => void;
    onViewDetail?: (trade: TradeHistory) => void;
}

const formatDuration = (seconds: number): string => {
    const d = Math.floor(seconds / 86400);
    const h = Math.floor((seconds % 86400) / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
};

const Stat = ({ label, children }: { label: string; children: React.ReactNode }) => (
    <div className="flex justify-between">
        <span>{label}</span>
        <span className="font-mono text-gray-200">{children}</span>
    </div>
);

export const TradePopover = ({ data, x, y, onClose, onViewDetail }: TradePopoverProps) => {
    const ref = useRef<HTMLDivElement>(null);

    useEffect(() => {
        const handleClick = (e: MouseEvent) => {
            if (ref.current && !ref.current.contains(e.target as Node)) onClose();
        };
        const handleKey = (e: KeyboardEvent) => {
            if (e.key === 'Escape') onClose();
        };
        document.addEventListener('mousedown', handleClick);
        document.addEventListener('keydown', handleKey);
        return () => {
            document.removeEventListener('mousedown', handleClick);
            document.removeEventListener('keydown', handleKey);
        };
    }, [onClose]);

    const isLive = data.type === 'live';
    const t = data.trade;

    // 공통 필드
    const side = t.side;
    const entryPrice = t.entry_price;
    const exitPrice = t.exit_price;
    const pnl = (isLive ? (t as TradeHistory).pnl : (t as RiskReferenceTrade).pnl) ?? 0;
    const pnlPct = (isLive ? (t as TradeHistory).pnl_pct : (t as RiskReferenceTrade).pnl_pct) ?? 0;
    const leverage = t.leverage;
    const amount = t.amount;
    const fees = t.fees;
    const slippage = t.slippage;

    // 타입별 필드
    const stakeAmount = isLive ? (entryPrice * amount / leverage) : (t as RiskReferenceTrade).stake_amount;
    const entryTime = isLive ? (t as TradeHistory).entry_time : (t as RiskReferenceTrade).entry_date;
    const exitTime = isLive ? (t as TradeHistory).exit_time : (t as RiskReferenceTrade).exit_date;
    const exitReason = isLive ? (t as TradeHistory).exit_reason : null;

    let durationSec = 0;
    if (isLive && (t as TradeHistory).exit_time) {
        durationSec = (new Date((t as TradeHistory).exit_time!).getTime() - new Date((t as TradeHistory).entry_time).getTime()) / 1000;
    } else if (!isLive) {
        durationSec = (t as RiskReferenceTrade).duration;
    }

    // Type/flag labels
    let typeLabel = '';
    let flagLabel: string | null = null;
    if (isLive) {
        const riskScale = (t as TradeHistory).custom_data?.risk_scale as number | undefined;
        if (riskScale != null && riskScale < 1.0) flagLabel = `Def ${riskScale}x`;
    } else {
        const bt = t as RiskReferenceTrade;
        const isBlocked = bt.flags.includes('blocked');
        const isDefensive = bt.flags.includes('defensive');
        const isSimulated = bt.flags.includes('simulated');
        typeLabel = isSimulated ? 'Sim' : 'BT';
        flagLabel = isBlocked ? 'Blk' : isDefensive ? 'Def' : null;
    }

    const style: React.CSSProperties = {
        left: x + 240 > window.innerWidth ? x - 240 : x,
        top: y + 300 > window.innerHeight ? y - 300 : y,
    };

    return (
        <div
            ref={ref}
            className="fixed z-50 bg-surface border border-border-subtle rounded-lg shadow-card-hover p-4 w-60 text-xs animate-fade-in"
            style={style}
        >
            {/* Header */}
            <div className="flex items-center gap-1.5 mb-3">
                {typeLabel && <span className="text-gray-500 font-medium">{typeLabel}</span>}
                <span className={`font-semibold ${side === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                    {side === 'LONG' ? 'Long' : 'Short'}
                </span>
                <span className="px-1.5 py-0.5 rounded border bg-yellow-500/10 text-yellow-400 border-yellow-500/20">
                    {leverage}x
                </span>
                {flagLabel && (
                    <span className={`ml-auto text-[9px] font-semibold rounded px-1 py-px ${
                        flagLabel === 'Blk' ? 'text-gray-400 bg-gray-500/10' : 'text-yellow-400 bg-yellow-500/10'
                    }`}>
                        {flagLabel}
                    </span>
                )}
            </div>

            {/* Stats */}
            <div className="space-y-1.5 text-gray-400">
                <Stat label="Entry Price">{entryPrice.toLocaleString()}</Stat>
                {exitPrice != null && <Stat label="Exit Price">{exitPrice.toLocaleString()}</Stat>}
                <Stat label="Amount">{amount}</Stat>
                <Stat label="Stake">{stakeAmount.toFixed(2)}</Stat>

                <div className="border-t border-border-subtle my-1.5" />

                <div className="flex justify-between">
                    <span>PnL</span>
                    <span className={`font-mono font-medium ${pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                        {pnl >= 0 ? '+' : ''}{pnl.toFixed(2)}
                        <span className="opacity-60 ml-1">({pnlPct >= 0 ? '+' : ''}{pnlPct.toFixed(2)}%)</span>
                    </span>
                </div>
                {(isLive || fees === null || fees > 0 || slippage > 0) && (
                    <div className="flex justify-between">
                        <span>Fees / Slip</span>
                        <span className="font-mono text-gray-500">{fees?.toFixed(2) ?? 'Unavailable'} / {data.type === 'live' ? formatSlippage(slippage, data.trade.slippage_availability, 2) : slippage.toFixed(2)}</span>
                    </div>
                )}
                {durationSec > 0 && (
                    <Stat label="Duration"><span className="text-gray-300">{formatDuration(durationSec)}</span></Stat>
                )}
                {exitReason && (
                    <Stat label="Exit"><span className="text-gray-300">{exitReason}</span></Stat>
                )}
            </div>

            {/* Date range + View Detail */}
            <div className="mt-2.5 pt-2 border-t border-border-subtle flex items-center justify-between">
                <span className="text-gray-500 text-[10px]">
                    {format(new Date(entryTime), 'yyyy-MM-dd HH:mm')}
                    {exitTime && ` → ${format(new Date(exitTime), 'MM-dd HH:mm')}`}
                </span>
                {isLive && onViewDetail && (
                    <button
                        onClick={() => { onViewDetail(data.trade as TradeHistory); onClose(); }}
                        className="text-[10px] text-blue-400 hover:text-blue-300 transition-colors"
                    >
                        Detail →
                    </button>
                )}
            </div>
        </div>
    );
};
