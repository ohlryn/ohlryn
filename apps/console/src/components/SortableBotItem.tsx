import { useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { GripVertical } from 'lucide-react';
import clsx from 'clsx';
import type { Position } from '../types';

interface SortableBotItemProps {
    id: string;
    pair: string;
    configName?: string;
    isSelected: boolean;
    isRunning: boolean;
    position?: Position;
    riskState?: 'normal' | 'defensive' | 'blocked' | 'no-ref' | 'disabled' | 'unavailable';
    onClick: () => void;
}

export const SortableBotItem = ({
    id,
    pair,
    configName,
    isSelected,
    isRunning,
    position,
    riskState,
    onClick,
}: SortableBotItemProps) => {
    const {
        attributes,
        listeners,
        setNodeRef,
        transform,
        transition,
        isDragging,
    } = useSortable({ id });

    const style = {
        transform: CSS.Transform.toString(transform),
        transition,
    };

    return (
        <div
            ref={setNodeRef}
            style={style}
            className={clsx(
                "group w-full text-left pl-8 pr-3.5 py-3 rounded-lg flex justify-between items-center transition-all relative cursor-pointer",
                isDragging && "opacity-50 z-50",
                isSelected
                    ? riskState === 'blocked'
                        ? "bg-red-500/10 text-red-400 border border-red-500/25"
                        : riskState === 'defensive'
                        ? "bg-yellow-500/10 text-yellow-400 border border-yellow-500/25"
                        : riskState === 'normal'
                        ? "bg-green-500/10 text-green-400 border border-green-500/25"
                        : riskState === 'no-ref'
                        ? "bg-gray-500/10 text-gray-400 border border-gray-500/25"
                        : "bg-blue-500/15 text-blue-400 border border-blue-500/25 shadow-glow-sm"
                    : "hover:bg-surface-elevated text-gray-400 hover:text-gray-200 border border-transparent"
            )}
            onClick={onClick}
        >
            {/* Drag Handle */}
            <span
                className={clsx(
                    "absolute left-1 top-1/2 -translate-y-1/2 cursor-grab active:cursor-grabbing transition-opacity",
                    isSelected ? "opacity-40 hover:opacity-100" : "opacity-0 group-hover:opacity-60 hover:!opacity-100"
                )}
                {...attributes}
                {...listeners}
                onClick={(e) => e.stopPropagation()}
            >
                <GripVertical className="w-3.5 h-3.5 text-gray-500" />
            </span>

            {/* Risk dot: normal=green, defensive=yellow, blocked=red, no-ref=gray */}
            {riskState === 'normal' && <span className="absolute left-[15px] top-1/2 -translate-y-1/2 w-1.5 h-1.5 rounded-full bg-green-400" />}
            {riskState === 'defensive' && <span className="absolute left-[15px] top-1/2 -translate-y-1/2 w-1.5 h-1.5 rounded-full bg-yellow-400" />}
            {riskState === 'blocked' && <span className="absolute left-[15px] top-1/2 -translate-y-1/2 w-1.5 h-1.5 rounded-full bg-red-400" />}
            {(riskState === 'no-ref' || riskState === 'unavailable') && <span className="absolute left-[15px] top-1/2 -translate-y-1/2 w-1.5 h-1.5 rounded-full bg-gray-500" />}

            {/* Side + Name */}
            <span className={clsx(
                "truncate mr-2 text-[13px] flex items-center gap-1.5",
                isSelected && "font-medium",
                position ? (position.unrealized_pnl_pct >= 0 ? "text-green-400" : "text-red-400") : ""
            )}>
                {position && (
                    <span className={clsx(
                        "text-[10px] font-bold shrink-0",
                        position.side === 'LONG' ? "text-emerald-400" : "text-red-400"
                    )}>
                        {position.side === 'LONG' ? 'L' : 'S'}
                    </span>
                )}
                <span className="min-w-0 flex flex-col">
                    <span className="truncate">{pair}</span>
                    {configName && (
                        <span className="truncate font-mono text-[10px] leading-3 text-gray-500">
                            {configName}
                        </span>
                    )}
                </span>
            </span>

            {/* PnL & Status */}
            <span className="flex items-center gap-2 shrink-0">
                {position && (
                    <span className={clsx(
                        "text-xs font-mono font-medium px-2 py-0.5 rounded",
                        position.unrealized_pnl_pct >= 0
                            ? "text-green-400 bg-green-500/10"
                            : "text-red-400 bg-red-500/10"
                    )}>
                        {position.unrealized_pnl >= 0 ? '+' : ''}{position.unrealized_pnl.toFixed(2)}
                        <span className="opacity-60 ml-0.5">({position.unrealized_pnl_pct >= 0 ? '+' : ''}{position.unrealized_pnl_pct.toFixed(2)}%)</span>
                    </span>
                )}
                <span className={clsx(
                    "w-2.5 h-2.5 rounded-full ring-2",
                    isRunning
                        ? "bg-green-400 ring-green-400/20"
                        : "bg-red-400 ring-red-400/20"
                )} />
            </span>
        </div>
    );
};
