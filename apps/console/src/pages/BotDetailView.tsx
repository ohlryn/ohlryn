import { botKey, positionForStrategy } from '../utils/botSelection';
import type { SensorDescriptor, SensorOptions } from '@dnd-kit/core';
import type { NavigateFunction } from 'react-router-dom';
import type { AccountData, BotStatusWithConnection, ConnectionStatus } from '../store/botStore';
import type { CommandStates } from '../utils/commands';
import type { QueryStatus } from '../utils/queryStatus';
import type { Venue } from '../utils/venue';
import type { LiveKline } from '../utils/liveKline';
import { QueryFeedback } from '../components/QueryFeedback';
import { ReferenceSummary } from '../components/ReferenceSummary';
import { Play, Square, AlertTriangle, X, Radio, Ban, HandCoins, ArrowUpRight } from 'lucide-react';
import clsx from 'clsx';
import { DndContext, closestCenter, type DragEndEvent } from '@dnd-kit/core';
import { SortableContext, verticalListSortingStrategy } from '@dnd-kit/sortable';
import { TradingChart } from '../components/TradingChart';
import type { GuideLine, ReferenceMode } from '../components/TradingChart';
import { TradeHistoryTable } from '../components/TradeHistoryTable';
import { PositionTable } from '../components/PositionTable';
import { GridOrderTable } from '../components/GridOrderTable';
import { TradeDetailModal } from '../components/TradeDetailModal';
import { SortableBotItem } from '../components/SortableBotItem';
import { PositionAllocationChart } from '../components/PositionAllocationChart';
import { StrategyOrderPanel } from '../components/StrategyOrderPanel';
import { SignalBar } from '../components/SignalBar';
import { BlockBadge, EntryBlockBanner, EntryBlockModal, EntryBlocksTable } from '../components/EntryBlocks';
import { activeBlocks } from '../utils/entryBlocks';
import { CommandFailure } from '../components/CommandFailure';
import { commandKey, failureOf, isPending } from '../utils/commands';
import type { EntryBlockInput } from '../services/api';
import type { AccountBalance, BotDetail, Candle, EntryBlock, GridOrder, Position, RiskReferenceTrade, RiskStatus, StreamStatus, TradeHistory } from '../types';
import { ChartLegend } from '../components/charts/ChartLegend';
import { TradePopover } from '../components/TradePopover';

export interface BotDetailViewProps {
    venue: Venue;
    selectedBotDetail: BotDetail | null;
    connectionId: string | undefined;
    startBot: (connectionId: string) => Promise<void>;
    starting: boolean;
    stopBot: (connectionId: string) => Promise<void>;
    stopping: boolean;
    commands: CommandStates;
    streamStatuses: StreamStatus[];
    expandedStream: string | null;
    setExpandedStream: React.Dispatch<React.SetStateAction<string | null>>;
    isDisconnected: boolean;
    connStatus: ConnectionStatus | undefined;
    connectionBots: BotStatusWithConnection[];
    sensors: SensorDescriptor<SensorOptions>[];
    handleDragEnd: (event: DragEndEvent) => void;
    pair: string | undefined;
    selectedConfig: string | undefined;
    globalPositions: Position[];
    entryBlocks: EntryBlock[];
    navigate: NavigateFunction;
    cancelPairOrders: (connectionId: string, pair: string, strategyId?: string) => Promise<void>;
    configName: string | undefined;
    cancellingPairOrders: boolean;
    cancelOrder: (connectionId: string, pair: string, ids: { client_order_id?: string; order_id?: string; }) => Promise<void>;
    detailStatus: QueryStatus | undefined;
    candlesStatus: QueryStatus | undefined;
    hasBotCandles: boolean;
    pairTradesQuery: QueryStatus | undefined;
    balanceQuery: QueryStatus | undefined;
    riskQuery: QueryStatus | undefined;
    blocksQuery: QueryStatus | undefined;
    liftBlock: (block: EntryBlock) => void;
    blockCommand: { key: string; failure: string | null; sending: boolean; } | null;
    riskStatus: RiskStatus | null;
    operatorTrades: TradeHistory[];
    tradeOrigin: "signal" | "all";
    setTradeOrigin: React.Dispatch<React.SetStateAction<"signal" | "all">>;
    referenceMode: ReferenceMode;
    referenceTrades: RiskReferenceTrade[];
    selectedBotCandles: Candle[];
    referenceAvailable: boolean;
    handleReferenceModeChange: (mode: ReferenceMode) => Promise<void>;
    diffOnly: boolean;
    setDiffOnly: React.Dispatch<React.SetStateAction<boolean>>;
    livePrice: number | null;
    isLoading: boolean;
    liveKline: LiveKline | null;
    chartTrades: TradeHistory[];
    chartGridOrders: GridOrder[];
    candlePrecision: number;
    setChartPopover: React.Dispatch<React.SetStateAction<{ type: "live"; trade: TradeHistory; x: number; y: number; } | { type: "bt"; trade: RiskReferenceTrade; x: number; y: number; } | null>>;
    historyLeadBars?: number;
    handleNearHistoryStart: () => void;
    activeTab: "positions" | "grid" | "blocks" | "history";
    setActiveTab: React.Dispatch<React.SetStateAction<"positions" | "grid" | "blocks" | "history">>;
    account: AccountData | undefined;
    selectedGlobalPosition: Position | null;
    leverageHere: number | null;
    manualEntry: (connectionId: string, pair: string, side: "long" | "short", stakeAmount?: number, leverage?: number) => Promise<boolean>;
    manualAdd: (connectionId: string, pair: string, stakeAmount: number) => Promise<boolean>;
    manualReduce: (connectionId: string, pair: string, amount: number) => Promise<boolean>;
    closePosition: (connectionId: string, pair: string, strategyId?: string) => Promise<boolean>;
    setBlockCommand: React.Dispatch<React.SetStateAction<{ key: string; failure: string | null; sending: boolean; } | null>>;
    setBlockModal: React.Dispatch<React.SetStateAction<boolean>>;
    closeAllPositions: (connectionId: string) => Promise<void>;
    accountBalance: AccountBalance | null | undefined;
    globalGridOrders: GridOrder[];
    cancelGridOrders: (connectionId: string) => Promise<void>;
    visibleGlobalTrades: TradeHistory[];
    tradesLimit: number;
    setTradesLimit: (value: number) => void;
    blockModal: boolean;
    saveBlock: (block: EntryBlockInput) => void;
    selectedTrade: TradeHistory | null;
    setSelectedTrade: React.Dispatch<React.SetStateAction<TradeHistory | null>>;
    chartPopover: { type: "live"; trade: TradeHistory; x: number; y: number; } | { type: "bt"; trade: RiskReferenceTrade; x: number; y: number; } | null;
}

export const BotDetailView = ({
    venue,
    selectedBotDetail,
    connectionId,
    startBot,
    starting,
    stopBot,
    stopping,
    commands,
    streamStatuses,
    expandedStream,
    setExpandedStream,
    isDisconnected,
    connStatus,
    connectionBots,
    sensors,
    handleDragEnd,
    pair,
    selectedConfig,
    globalPositions,
    entryBlocks,
    navigate,
    cancelPairOrders,
    configName,
    cancellingPairOrders,
    cancelOrder,
    detailStatus,
    candlesStatus,
    hasBotCandles,
    pairTradesQuery,
    balanceQuery,
    riskQuery,
    blocksQuery,
    liftBlock,
    blockCommand,
    riskStatus,
    operatorTrades,
    tradeOrigin,
    setTradeOrigin,
    referenceMode,
    referenceTrades,
    selectedBotCandles,
    referenceAvailable,
    handleReferenceModeChange,
    diffOnly,
    setDiffOnly,
    livePrice,
    isLoading,
    liveKline,
    chartTrades,
    chartGridOrders,
    candlePrecision,
    setChartPopover,
    handleNearHistoryStart,
    historyLeadBars,
    activeTab,
    setActiveTab,
    account,
    selectedGlobalPosition,
    leverageHere,
    manualEntry,
    manualAdd,
    manualReduce,
    closePosition,
    setBlockCommand,
    setBlockModal,
    closeAllPositions,
    accountBalance,
    globalGridOrders,
    cancelGridOrders,
    visibleGlobalTrades,
    tradesLimit,
    setTradesLimit,
    blockModal,
    saveBlock,
    selectedTrade,
    setSelectedTrade,
    chartPopover,
}: BotDetailViewProps) => {
    const loadingLabel = detailStatus?.error
        ? `Unable to load ${pair ?? 'bot'}`
        : `Loading ${pair ?? ''}${selectedConfig ? ` · ${selectedConfig}` : ''}…`;

    const tabs = [
        { key: 'positions' as const, label: 'Open Positions', count: globalPositions.length },
        { key: 'grid' as const, label: 'Active Grid Orders', count: globalGridOrders.length },
        { key: 'blocks' as const, label: 'Entry Blocks', count: entryBlocks.filter(b => b.status === 'active' || b.status === 'scheduled').length },
        { key: 'history' as const, label: 'Trade History', count: visibleGlobalTrades.length },
    ];

    const signal = selectedBotDetail?.signal ?? null;
    const manualPosition = selectedBotDetail?.manual_position ?? null;
    const blocksHere = selectedBotDetail && configName ? activeBlocks(entryBlocks, configName, selectedBotDetail.status.pair) : [];
    const operatorBlocked = selectedBotDetail && configName ? activeBlocks(entryBlocks, configName, selectedBotDetail.status.pair, true).length > 0 : false;
    const botWideBlock = entryBlocks.some(b => b.status === 'active' && b.scope === 'bot');
    const guideLines: GuideLine[] = [];
    if (signal?.plan) {
        guideLines.push({ price: signal.plan.price, color: '#3b82f6', title: `Plan ${signal.plan.side.toUpperCase()} until ${new Date(signal.plan.valid_until).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}` });
    }
    if (manualPosition) {
        guideLines.push({ price: manualPosition.average_price, color: '#c4b5fd', title: `Manual ${manualPosition.side === 'long' ? 'L' : 'S'} ${manualPosition.amount}`, dotted: true });
    }
    const closedOperator = operatorTrades.filter(t => !t.is_open);
    const operatorPnl = closedOperator.reduce((sum, t) => sum + (t.pnl ?? 0), 0);
    const bottomPanelHeightPx = activeTab === 'positions'
        ? Math.min(520, Math.max(340, 142 + globalPositions.length * 34))
        : undefined;

    return (
        <div className="flex h-full min-h-0 overflow-hidden bg-surface-base text-white">
            {/* LEFT SIDEBAR: Bot List & Status */}
            <div className="w-80 flex flex-col border-r border-border-subtle bg-surface">
                {/* Header + Controls */}
                <div className="p-4 border-b border-border-subtle">
                    <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                        <h1 className="text-lg font-bold tracking-tight">Bots</h1>
                    </div>
                    {selectedBotDetail && (
                        <div className="flex gap-1.5">
                            <button
                                onClick={() => connectionId && startBot(connectionId)}
                                disabled={selectedBotDetail.status.is_running || starting}
                                className={clsx(
                                    "flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all",
                                    selectedBotDetail.status.is_running || starting
                                        ? "bg-green-900/20 text-green-800 cursor-not-allowed"
                                        : "bg-green-600 hover:bg-green-500 text-white"
                                )}
                            >
                                <Play className="w-3 h-3" /> {starting ? 'Starting…' : 'Start'}
                            </button>
                            <button
                                onClick={() => connectionId && stopBot(connectionId)}
                                disabled={!selectedBotDetail.status.is_running || stopping}
                                className={clsx(
                                    "flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all",
                                    !selectedBotDetail.status.is_running || stopping
                                        ? "bg-red-900/20 text-red-800 cursor-not-allowed"
                                        : "bg-red-600 hover:bg-red-500 text-white"
                                )}
                            >
                                <Square className="w-3 h-3" /> {stopping ? 'Stopping…' : 'Stop'}
                            </button>
                        </div>
                    )}
                    </div>
                    {selectedBotDetail && (
                        <CommandFailure message={failureOf(commands, commandKey.start) ?? failureOf(commands, commandKey.stop)} className="mt-2" />
                    )}
                </div>

                {/* Stream Status */}
                {streamStatuses.length > 0 && (
                    <div className="px-4 py-2.5 border-b border-border-subtle bg-surface-elevated/50">
                        <div className="flex gap-2">
                            {streamStatuses.map(s => {
                                const unavailable = s.connection_state === 'unknown' || (s.availability !== undefined && s.availability !== 'available');
                            const stateColor = unavailable ? 'bg-gray-500/15 text-gray-400 border-gray-500/20' : s.connection_state === 'connected'
                                    ? 'bg-green-500/15 text-green-400 border-green-500/20'
                                    : s.connection_state === 'reconnecting'
                                    ? 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20'
                                    : 'bg-red-500/15 text-red-400 border-red-500/20';
                                const expectedCount = s.expected.length > 0 ? s.expected.length : s.registered.length;
                                const missingExpected = s.missing_expected.length;
                                const hasIssue = s.failed.length > 0 || missingExpected > 0 || s.registered.length !== s.active.length;
                                const isExpanded = expandedStream === s.stream_type;
                                return (
                                    <button
                                        key={s.stream_type}
                                        onClick={() => setExpandedStream(isExpanded ? null : s.stream_type)}
                                        className={`flex items-center gap-1.5 text-xs border rounded-lg px-2 py-1 transition-all ${hasIssue && !unavailable ? 'bg-red-500/15 text-red-400 border-red-500/20' : stateColor} ${isExpanded ? 'ring-1 ring-white/20' : 'hover:brightness-125'}`}
                                    >
                                        <Radio className="w-3 h-3" />
                                        <span className="font-medium">{s.stream_type}</span>
                                        <span className="opacity-70">{unavailable ? 'Unavailable' : `${s.active.length}/${expectedCount}`}</span>
                                    </button>
                                );
                            })}
                        </div>
                        {expandedStream && (() => {
                            const s = streamStatuses.find(st => st.stream_type === expandedStream);
                            if (!s) return null;
                            if (s.connection_state === 'unknown' || (s.availability !== undefined && s.availability !== 'available')) return <div className="mt-2 text-xs text-gray-400">Stream subscription state unavailable</div>;
                            return (
                                <div className="mt-2 text-xs space-y-1.5">
                                    {s.active.length > 0 && (
                                        <div>
                                            <span className="text-gray-500">Active</span>
                                            <div className="flex flex-wrap gap-1 mt-1">
                                                {s.active.map(name => (
                                                    <span key={name} className="px-1.5 py-0.5 rounded bg-green-500/10 text-green-400 border border-green-500/20">{name}</span>
                                                ))}
                                            </div>
                                        </div>
                                    )}
                                    {s.pending.length > 0 && (
                                        <div>
                                            <span className="text-gray-500">Pending</span>
                                            <div className="flex flex-wrap gap-1 mt-1">
                                                {s.pending.map(name => (
                                                    <span key={name} className="px-1.5 py-0.5 rounded bg-yellow-500/10 text-yellow-400 border border-yellow-500/20">{name}</span>
                                                ))}
                                            </div>
                                        </div>
                                    )}
                                    {s.failed.length > 0 && (
                                        <div>
                                            <span className="text-gray-500">Failed</span>
                                            <div className="flex flex-wrap gap-1 mt-1">
                                                {s.failed.map(name => (
                                                    <span key={name} className="px-1.5 py-0.5 rounded bg-red-500/10 text-red-400 border border-red-500/20">{name}</span>
                                                ))}
                                            </div>
                                        </div>
                                    )}
                                    {s.missing_expected.length > 0 && (
                                        <div>
                                            <span className="text-gray-500">Missing expected</span>
                                            <div className="flex flex-wrap gap-1 mt-1">
                                                {s.missing_expected.map(name => (
                                                    <span key={name} className="px-1.5 py-0.5 rounded bg-red-500/10 text-red-400 border border-red-500/20">{name}</span>
                                                ))}
                                            </div>
                                        </div>
                                    )}
                                    {s.active.length === 0 && s.pending.length === 0 && s.failed.length === 0 && s.missing_expected.length === 0 && (
                                        <span className="text-gray-600">No subscriptions</span>
                                    )}
                                </div>
                            );
                        })()}
                    </div>
                )}

                {/* Connection Error */}
                {isDisconnected && (
                    <div className="px-4 py-2.5 border-b border-red-500/20 bg-red-500/5">
                        <div className="flex items-center gap-2 text-xs text-red-400">
                            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                            <span>{connStatus?.error || 'Connection lost'}</span>
                        </div>
                    </div>
                )}

                {botWideBlock && (
                    <div className="px-4 py-2.5 border-b border-orange-500/20 bg-orange-500/5 text-xs text-orange-300 flex items-center gap-2">
                        <Ban className="w-3.5 h-3.5" aria-hidden />Entries blocked for the whole bot
                    </div>
                )}

                {/* Bot List */}
                <div className="flex-1 overflow-y-auto border-b border-border-subtle">
                    <div className="p-3">
                        <h3 className="text-[10px] font-semibold text-gray-600 uppercase tracking-wider mb-3 px-2">Bots ({connectionBots.length})</h3>
                        <DndContext
                            sensors={sensors}
                            collisionDetection={closestCenter}
                            onDragEnd={handleDragEnd}
                        >
                            <SortableContext
                                items={connectionBots.map(botKey)}
                                strategy={verticalListSortingStrategy}
                            >
                                <div className="space-y-1">
                                    {connectionBots.map((bot) => {
                                        const id = botKey(bot);
                                        const isSelected = bot.pair === pair && bot.connectionId === connectionId && (!selectedConfig || selectedConfig === bot.config_name);
                                        const pos = positionForStrategy(globalPositions, bot.pair, bot.config_name);
                                        return (
                                            <SortableBotItem
                                                key={id}
                                                id={id}
                                                pair={bot.pair}
                                                configName={bot.config_name}
                                                isSelected={isSelected}
                                                isRunning={bot.is_running}
                                                position={pos ?? undefined}
                                                entriesBlocked={activeBlocks(entryBlocks, bot.config_name, bot.pair).length > 0}
                                                onClick={() => navigate(`/bot/${bot.connectionId}/${encodeURIComponent(bot.pair)}?config=${encodeURIComponent(bot.config_name)}`)}
                                            />
                                        );
                                    })}
                                </div>
                            </SortableContext>
                        </DndContext>
                    </div>
                </div>

                {/* Open Orders (Bot Specific) */}
                <div className="h-1/3 flex flex-col bg-surface-elevated border-t border-border-subtle">
                    <div className="flex-1 overflow-y-auto p-4">
                        <div className="flex justify-between items-center mb-3">
                            <h2 className="text-xs font-semibold text-gray-400 uppercase tracking-wider">
                                Open Orders {selectedBotDetail ? `(${selectedBotDetail.active_orders.length})` : ''}
                            </h2>
                            {selectedBotDetail && selectedBotDetail.active_orders.length > 0 && (
                                <button
                                    onClick={() => connectionId && pair && cancelPairOrders(connectionId, pair, configName)}
                                    disabled={cancellingPairOrders}
                                    className="text-xs text-red-400 hover:text-red-300 transition-colors disabled:opacity-60 disabled:cursor-not-allowed"
                                >
                                    {cancellingPairOrders ? 'Cancelling…' : 'Cancel All'}
                                </button>
                            )}
                        </div>
                        {selectedBotDetail ? (
                            <>
                                <CommandFailure message={failureOf(commands, commandKey.cancelPairOrders(pair ?? '', configName))} className="mb-2" />
                                <div className="space-y-1.5">
                                    {selectedBotDetail.active_orders.map(order => {
                                        const cancelKey = commandKey.cancelOrder(pair ?? '', order.client_order_id ?? '');
                                        const cancelling = isPending(commands, cancelKey);
                                        return (
                                        <div key={order.order_id} className="bg-surface-overlay border border-border-subtle p-2.5 rounded-lg text-xs flex justify-between items-center">
                                            <div>
                                                <span className={order.side === 'BUY' ? "text-green-400 font-semibold" : "text-red-400 font-semibold"}>
                                                    {order.side}
                                                </span>
                                                <span className="ml-1.5 text-gray-400">{order.type}</span>
                                                <div className="text-gray-500 mt-0.5 font-mono">@{order.price} ({order.amount})</div>
                                            </div>
                                            <div className="flex items-center gap-2">
                                                <span className="text-gray-600 text-[10px]">{order.tag || '-'}</span>
                                                <button
                                                    onClick={() => connectionId && pair && order.client_order_id && cancelOrder(connectionId, pair, { client_order_id: order.client_order_id })}
                                                    disabled={cancelling}
                                                    className="p-0.5 rounded hover:bg-red-500/20 text-gray-600 hover:text-red-400 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                                                    title={cancelling ? 'Cancelling…' : 'Cancel order'}
                                                >
                                                    {cancelling ? <span className="text-[10px]">…</span> : <X className="w-3.5 h-3.5" />}
                                                </button>
                                            </div>
                                        </div>
                                        );
                                    })}
                                    {selectedBotDetail.active_orders.length === 0 && (
                                        <div className="text-center text-gray-600 py-4 text-xs">No Active Orders</div>
                                    )}
                                </div>
                            </>
                        ) : (
                            <div className="text-center text-gray-600 py-4 text-xs">…</div>
                        )}
                    </div>
                </div>

            </div>

            {/* MAIN CONTENT */}
            <div className="flex-1 flex flex-col min-w-0 min-h-0">
                {/* Error Banner */}
                {isDisconnected && (
                    <div className="flex items-center justify-between px-4 py-2 bg-red-500/10 border-b border-red-500/20 text-red-400 text-sm shrink-0 animate-fade-in">
                        <div className="flex items-center gap-2">
                            <AlertTriangle className="w-4 h-4 shrink-0" />
                            <span>Connection lost: {connStatus?.error}</span>
                        </div>
                    </div>
                )}

                <div className="flex flex-wrap shrink-0 border-b border-border-subtle">
                    <QueryFeedback label="Detail" status={detailStatus} />
                    <QueryFeedback label="Candles" status={candlesStatus} />
                    {hasBotCandles && <QueryFeedback label="Chart trades" status={pairTradesQuery} />}
                    <QueryFeedback label="Balance" status={balanceQuery} />
                    <QueryFeedback label="Risk" status={riskQuery} />
                    <QueryFeedback label="Entry blocks" status={blocksQuery} />
                </div>

                {blocksHere[0] && (
                    <EntryBlockBanner
                        block={blocksHere[0]}
                        onLift={() => liftBlock(blocksHere[0])}
                        lifting={!!blockCommand?.sending && blockCommand.key === `lift:${blocksHere[0].block_id}`}
                    />
                )}

                {riskStatus && <section className="px-5 py-2 border-b border-border-subtle shrink-0 bg-surface">
                    <div className="flex items-center gap-2 mb-1">
                        <h2 className="text-xs text-gray-400">Reference Backtest</h2>
                        {operatorTrades.length > 0 && (
                            <div className="flex items-center bg-gray-800 rounded-lg p-0.5 ml-2" role="group" aria-label="Live trades shown">
                                {([['all', 'All live trades'], ['signal', 'Signal only']] as const).map(([mode, label]) => (
                                    <button key={mode} type="button" aria-pressed={tradeOrigin === mode} onClick={() => setTradeOrigin(mode)} className={clsx('px-2 py-0.5 rounded-md text-[11px]', tradeOrigin === mode ? 'bg-surface-overlay text-white' : 'text-gray-500')}>{label}</button>
                                ))}
                            </div>
                        )}
                    </div>
                    <details>
                        <summary className="cursor-pointer text-[11px] text-gray-500 list-none flex flex-wrap gap-x-4 font-mono">
                            <span>{riskStatus.strategy_id}</span>
                            {operatorTrades.length > 0 && (tradeOrigin === 'all'
                                ? <span className="text-violet-300/80">{operatorTrades.length} operator trade{operatorTrades.length === 1 ? '' : 's'} (not in the backtest) · closed PnL {operatorPnl >= 0 ? '+' : ''}{operatorPnl.toFixed(2)}</span>
                                : <span className="text-gray-600">operator trades hidden</span>)}
                            <span className="text-blue-300">details</span>
                        </summary>
                        <ReferenceSummary status={riskStatus} trades={referenceMode === 'none' ? undefined : referenceTrades} />
                    </details>
                </section>}

                {/* Top: Chart */}
                <div className="flex-1 min-h-0 relative border-b border-border-subtle bg-surface-base">
                    {/* The chart is drawn as soon as its bars are here: a slow detail
                        (a second, on a busy bot) no longer holds back the candles that
                        arrived before it. Until it answers, the header says so and no
                        command control for this selection renders; indicators and the
                        price lines it carries appear when it does. */}
                    {selectedBotDetail || selectedBotCandles.length > 0 ? (
                        <>
                            {/* Header Bar */}
                            {selectedBotDetail ? (
                                <div className="absolute top-0 left-0 right-0 z-10 flex justify-between items-center px-5 py-2.5 bg-surface/80 backdrop-blur-md border-b border-border-subtle/50">
                                    <div className="flex items-center gap-2 flex-wrap">
                                        <span className="font-bold text-white mr-2">{selectedBotDetail.status.pair}</span>
                                        <span className="text-xs text-gray-500">{selectedBotDetail.status.timeframe} &middot; {selectedBotDetail.status.strategy_name}</span>
                                        <BlockBadge blocks={entryBlocks} strategyId={selectedBotDetail.status.config_name} symbol={selectedBotDetail.status.pair} />
                                        {manualPosition && (
                                            <button
                                                type="button"
                                                onClick={() => navigate(`/manual/${connectionId}?sym=${encodeURIComponent(manualPosition.instrument_id)}`)}
                                                className="flex items-center gap-1 text-[11px] font-medium px-2 py-0.5 rounded bg-violet-500/15 text-violet-300 border border-violet-500/25 hover:bg-violet-500/25"
                                            >
                                                <HandCoins className="w-3 h-3" aria-hidden />
                                                Manual {manualPosition.side === 'long' ? 'L' : 'S'} {manualPosition.amount} on this symbol
                                                <ArrowUpRight className="w-3 h-3" aria-hidden />
                                            </button>
                                        )}
                                    </div>
                                    <div className="flex items-center gap-4">
                                        {referenceAvailable && riskStatus && (
                                            <div className="flex items-center bg-gray-800 rounded-lg p-0.5 text-sm">
                                                {([
                                                    { mode: 'none' as ReferenceMode, label: 'Trades', show: true },
                                                    { mode: 'fullbt' as ReferenceMode, label: 'vs Original', show: riskStatus.has_reference },
                                                ] as const).filter(item => item.show).map(({ mode, label }) => (
                                                    <button
                                                        key={mode}
                                                        onClick={() => handleReferenceModeChange(mode)}
                                                        className={clsx(
                                                            'px-3 py-1 rounded-md text-xs font-medium transition-colors',
                                                            referenceMode === mode
                                                                ? 'bg-gray-600 text-white'
                                                                : 'text-gray-500 hover:text-gray-300'
                                                        )}
                                                    >
                                                        {label}
                                                    </button>
                                                ))}
                                            </div>
                                        )}
                                        {referenceMode !== 'none' && (
                                            <label className="flex items-center gap-1.5 text-[11px] text-gray-500 hover:text-gray-300 cursor-pointer select-none">
                                                <input
                                                    type="checkbox"
                                                    checked={diffOnly}
                                                    onChange={e => setDiffOnly(e.target.checked)}
                                                    className="w-3 h-3 rounded border-gray-600 bg-gray-800 text-blue-500 focus:ring-0 focus:ring-offset-0"
                                                />
                                                Diff only
                                            </label>
                                        )}
                                        <div className="font-mono text-white text-lg font-bold tabular-nums">
                                            {livePrice?.toFixed(selectedBotDetail.status.price_precision)}
                                        </div>
                                    </div>
                                </div>
                            ) : (
                                <div data-testid="bot-detail-loading" role="status" aria-busy={isLoading} className="absolute top-0 left-0 right-0 z-10 flex items-center px-5 py-2.5 bg-surface/80 backdrop-blur-md border-b border-border-subtle/50 text-gray-500 text-sm">
                                    <span>{loadingLabel}</span>
                                </div>
                            )}

                            <ChartLegend referenceMode={referenceMode} />
                            <div className="w-full h-full pt-10"> {/* Padding top for header */}
                                {selectedBotCandles.length > 0 ? (
                                    <TradingChart
                                        data={selectedBotCandles}
                                        currentPrice={livePrice}
                                        liveKline={liveKline}
                                        chartConfig={selectedBotDetail?.chart_config}
                                        trades={chartTrades}
                                        gridOrders={chartGridOrders}
                                        position={selectedBotDetail?.position}
                                        activeOrders={selectedBotDetail?.active_orders}
                                        pricePrecision={selectedBotDetail?.status.price_precision ?? candlePrecision}
                                        onTradeClick={(trade, x, y) => setChartPopover({ type: 'live', trade, x, y })}
                                        onRefTradeClick={(trade, x, y) => setChartPopover({ type: 'bt', trade, x, y })}
                                        referenceTrades={referenceTrades}
                                        referenceMode={referenceMode}
                                        diffOnly={diffOnly}
                                        onNearHistoryStart={handleNearHistoryStart}
                                        historyLeadBars={historyLeadBars}
                                        guideLines={guideLines}
                                    />
                                ) : (
                                    <div className="h-full flex items-center justify-center text-gray-600">
                                        {candlesStatus?.lastSuccess !== undefined ? 'No candles available' : 'Waiting for candles…'}
                                    </div>
                                )}
                            </div>
                        </>
                    ) : (
                        // The selected pair's detail hasn't arrived yet (first load or a
                        // switch to a different bot). The sidebar and page frame stay up;
                        // only this area reports the wait, and no command controls for the
                        // previous selection render here.
                        <div data-testid="bot-detail-loading" role="status" aria-busy={isLoading} className="h-full flex items-center justify-center text-gray-500 text-sm gap-2">
                            {/* The error itself is already shown above, in the error banner
                                that stays in the body regardless of selectedBotDetail. */}
                            <span>{loadingLabel}</span>
                        </div>
                    )}
                </div>

                {/* Bottom: Tabs & Tables (GLOBAL VIEW) */}
                <div
                    className={clsx(
                        "min-h-[200px] shrink-0 flex flex-col bg-surface",
                        activeTab !== 'positions' && "h-1/3"
                    )}
                    style={bottomPanelHeightPx ? { height: `${bottomPanelHeightPx}px` } : undefined}
                >
                    <div className="flex gap-1 px-2 pt-2 border-b border-border-subtle">
                        {tabs.map(tab => (
                            <button
                                key={tab.key}
                                onClick={() => setActiveTab(tab.key)}
                                className={clsx(
                                    "px-4 py-2.5 text-sm font-medium rounded-t-lg transition-all relative",
                                    activeTab === tab.key
                                        ? "bg-surface-elevated text-white border border-border-subtle border-b-transparent -mb-px"
                                        : "text-gray-500 hover:text-gray-300 hover:bg-surface-elevated/50"
                                )}
                            >
                                {tab.label}
                                {tab.count > 0 && (
                                    <span className="ml-2 px-1.5 py-0.5 rounded-full bg-blue-500/20 text-blue-400 text-[10px] font-semibold">
                                        {tab.count}
                                    </span>
                                )}
                            </button>
                        ))}
                    </div>

                    <div className="flex-1 min-h-0 overflow-hidden">
                        {activeTab === 'positions' && (
                            <div className="flex h-full min-h-0">
                                <div className="flex-1 min-w-0 min-h-0 overflow-hidden flex flex-col">
                                    <div className="shrink-0">
                                        {selectedBotDetail && account?.positions !== undefined ? (
                                            <>
                                                <SignalBar signal={signal} timeframe={selectedBotDetail.status.timeframe} />
                                                <StrategyOrderPanel
                                                    venue={venue}
                                                    strategyId={selectedBotDetail.status.config_name}
                                                    pair={selectedBotDetail.status.pair}
                                                    currentPosition={selectedGlobalPosition}
                                                    currentPrice={livePrice ?? null}
                                                    leverage={leverageHere}
                                                    lastDecision={signal?.decision ?? null}
                                                    strategyBlocked={blocksHere.length > 0}
                                                    operatorBlocked={operatorBlocked}
                                                    onManualEntry={async (side, amt) => !!connectionId && !!pair && await manualEntry(connectionId, pair, side, amt)}
                                                    onManualAdd={async (amt) => !!connectionId && !!pair && await manualAdd(connectionId, pair, amt)}
                                                    onManualReduce={async (amt) => !!connectionId && !!pair && await manualReduce(connectionId, pair, amt)}
                                                    onClose={async () => {
                                                        if (!connectionId) return false;
                                                        return closePosition(connectionId, selectedBotDetail.status.pair, selectedBotDetail.status.config_name);
                                                    }}
                                                    onBlock={() => { setBlockCommand(null); setBlockModal(true); }}
                                                    failure={failureOf(commands, commandKey.manual)
                                                        ?? failureOf(commands, commandKey.closePosition(selectedBotDetail.status.pair, selectedBotDetail.status.config_name))}
                                                />
                                            </>
                                        ) : (
                                            // selectedGlobalPosition needs selectedBotDetail.status.pair, so
                                            // without a detail this panel cannot know the selected pair's real
                                            // position -- it would otherwise draw as "no position" (entry mode,
                                            // both sides enabled) regardless of what the pair actually holds.
                                            <div className="text-center text-gray-600 py-4 text-xs">…</div>
                                        )}
                                    </div>
                                    <QueryFeedback label="Positions" status={account?.queries?.positions} />
                                    {account?.positions !== undefined && <PositionTable
                                        venue={venue}
                                        positions={globalPositions}
                                        onClosePosition={(p, strategyId) => connectionId && closePosition(connectionId, p, strategyId)}
                                        onCloseAll={() => connectionId && closeAllPositions(connectionId)}
                                        commands={commands}
                                    />}
                                </div>
                                {globalPositions.length > 0 && (
                                    <PositionAllocationChart
                                        positions={globalPositions}
                                        accountBalance={accountBalance ?? null}
                                    />
                                )}
                            </div>
                        )}
                        {activeTab === 'grid' && <div className="flex flex-col h-full">
                            <QueryFeedback label="Grid orders" status={account?.queries?.gridOrders} />
                            {account?.gridOrders !== undefined && <div className="flex-1 min-h-0"><GridOrderTable
                                key={connectionId}
                                orders={globalGridOrders}
                                onCancelOrder={(p, orderId) => connectionId && cancelOrder(connectionId, p, { order_id: orderId })}
                                onCancelAll={() => {
                                    if (!connectionId) return;
                                    cancelGridOrders(connectionId);
                                }}
                                commands={commands}
                            /></div>}
                        </div>}
                        {activeTab === 'blocks' && blocksQuery?.lastSuccess !== undefined && (
                            <EntryBlocksTable
                                blocks={entryBlocks}
                                onNew={() => { setBlockCommand(null); setBlockModal(true); }}
                                onLift={liftBlock}
                                pending={id => !!blockCommand?.sending && blockCommand.key === `lift:${id}`}
                            />
                        )}
                        {activeTab === 'history' && <div className="flex flex-col h-full">
                            <QueryFeedback label="Trade history" status={account?.queries?.trades} />
                            {account?.trades !== undefined && <div className="flex-1 min-h-0"><TradeHistoryTable
                                venue={venue}
                                key={connectionId}
                                trades={visibleGlobalTrades}
                                hasMore={tradesLimit > 0 && visibleGlobalTrades.length >= tradesLimit}
                                onLoadAll={() => setTradesLimit(0)}
                            /></div>}
                        </div>}
                    </div>
                </div>
            </div>

            {blockModal && selectedBotDetail && (
                <EntryBlockModal
                    strategyId={selectedBotDetail.status.config_name}
                    symbol={selectedBotDetail.status.pair}
                    strategiesOnSymbol={connectionBots.filter(b => b.pair === selectedBotDetail.status.pair).map(b => b.config_name)}
                    botStrategies={connectionBots.length}
                    onSave={saveBlock}
                    onClose={() => setBlockModal(false)}
                    sending={!!blockCommand?.sending && blockCommand.key === 'new'}
                    failure={blockCommand?.key === 'new' ? blockCommand.failure : null}
                />
            )}
            {blockCommand?.failure && blockCommand.key !== 'new' && (
                <div role="alert" className="fixed right-6 bottom-6 z-50 max-w-sm text-xs px-3 py-2 rounded-lg border bg-red-500/15 text-red-200 border-red-500/30">{blockCommand.failure}</div>
            )}

            {/* Trade Detail Modal */}
            {selectedTrade && (
                <TradeDetailModal venue={venue} trade={selectedTrade} onClose={() => setSelectedTrade(null)} />
            )}

            {/* Chart Trade Popover (live + BT 공통) */}
            {chartPopover && (
                <TradePopover
                    venue={venue}
                    data={chartPopover.type === 'live'
                        ? { type: 'live', trade: chartPopover.trade as TradeHistory }
                        : { type: 'bt', trade: chartPopover.trade as RiskReferenceTrade }
                    }
                    x={chartPopover.x}
                    y={chartPopover.y}
                    onClose={() => setChartPopover(null)}
                    onViewDetail={(trade) => { setChartPopover(null); setSelectedTrade(trade); }}
                />
            )}
        </div>
    );
};
