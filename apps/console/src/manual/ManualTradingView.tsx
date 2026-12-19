import type { BotConnection } from '../store/connectionStore';
import type { Venue } from '../utils/venue';
import type {
    AccountOrderObservation, Candle, ChartSetting, EntryBlock, ManualExitLevel, ManualHolding,
    ManualOrder, ManualQuote, ManualSection,
} from '../types';
import type {
    ExitLevelInput, getAccountOrderPage, getManualHistory, getManualQuote, getManualRisk, searchManualInstruments,
} from '../services/api';
import { ChartTools } from './ChartTools';
import type { useManualFills } from './useManualFills';
import type { useManualChartData, useChartCalculation } from './useManualChart';
import { CancelOrderDialog, type CancelReview } from './CancelOrderDialog';
import type { useCommands } from './useManual';
import { ManualSidebar } from './ManualSidebar';
import { OrderTicket } from './OrderTicket';
import { ManualChart, type ClickMode, type OrderMove, type OrderChange, type LevelSource } from './ManualChart';
import { ManualTabs, type ManualTab } from './ManualTabs';
import { ExitLevelDialog, type LevelEdit } from './ExitLevelDialog';
import { figures, fmt, qty, type EditedLevel, type Side, type TicketState } from './model';

export interface ManualTradingViewProps {
    search: typeof searchManualInstruments;
    readHistory: typeof getManualHistory;
    readOrders: typeof getAccountOrderPage;
    readQuote: typeof getManualQuote;
    readRisk: typeof getManualRisk;
    connection: BotConnection;
    section: ManualSection;
    instrument: string;
    select: (symbol: string) => void;
    commands: Pick<ReturnType<typeof useCommands>, 'sending' | 'failure' | 'failures' | 'clear'>;
    watch: (symbol: string, watched: boolean) => void;
    cancelById: (id: string) => void;
    reduce: (holding: ManualHolding, amount: number) => Promise<string | null>;
    close: (holding: ManualHolding) => Promise<string | null>;
    release: (holding: ManualHolding) => Promise<string | null>;
    adopt: (symbol: string, residual: number) => void;
    cancelOrder: (order: ManualOrder) => void;
    cancelExternal: (order: AccountOrderObservation) => void;
    setTab: React.Dispatch<React.SetStateAction<ManualTab>>;
    chartData: ReturnType<typeof useManualChartData>;
    timeframe: string;
    setTimeframe: React.Dispatch<React.SetStateAction<string>>;
    settings: ChartSetting[];
    saveSettings: (next: ChartSetting[]) => void;
    indicators: ReturnType<typeof useChartCalculation>;
    fills: ReturnType<typeof useManualFills>;
    quote: ManualQuote | null;
    holding: ManualHolding | null;
    venue: Venue;
    fundingLeft: number | null;
    entryPick: { role: "tp" | "sl"; index: number; } | null;
    clickMode: ClickMode;
    setEntryPick: React.Dispatch<React.SetStateAction<{ role: "tp" | "sl"; index: number; } | null>>;
    setClickMode: React.Dispatch<React.SetStateAction<ClickMode>>;
    chartKey: string;
    chartWindow: (start: number, end: number) => void;
    candles: Candle[];
    candleSeconds: number;
    orders: ManualOrder[];
    ticket: TicketState;
    setTicket: React.Dispatch<React.SetStateAction<TicketState>>;
    requestLevel: (role: "tp" | "sl", price: number, source?: LevelSource) => void;
    changeExit: (level: ManualExitLevel, change: { price?: number; fraction?: number | null; }) => Promise<boolean>;
    cancelExit: (target: ManualHolding, level: ManualExitLevel) => void;
    closeFromChart: () => void;
    replaceOrder: (order: ManualOrder, change: OrderChange) => Promise<OrderMove>;
    toast: { element: React.ReactNode };
    tab: ManualTab;
    precision: (symbol: string) => number;
    saveLevels: (target: ManualHolding, draft: EditedLevel[]) => Promise<string | null>;
    confirm: { element: React.ReactNode };
    adoptToStrategy: (symbol: string, residual: number) => Promise<void>;
    available: number | null;
    wallet: number | null;
    unrealized: number | null;
    blocks: EntryBlock[];
    place: (side: Side) => Promise<void>;
    levelEdit: LevelEdit | null;
    estimateLevel: (price: number, size: number | null) => { side: Side | null; quantity: number | null; pnl: number | null; };
    saveLevel: (level: ExitLevelInput) => Promise<string | null>;
    setLevelEdit: React.Dispatch<React.SetStateAction<LevelEdit | null>>;
    cancelReview: CancelReview | null;
    setCancelReview: React.Dispatch<React.SetStateAction<CancelReview | null>>;
}

export const ManualTradingView = ({
    search,
    readHistory,
    readOrders,
    readQuote,
    readRisk,
    connection,
    section,
    instrument,
    select,
    commands,
    watch,
    cancelById,
    reduce,
    close,
    release,
    adopt,
    cancelOrder,
    cancelExternal,
    setTab,
    chartData,
    timeframe,
    setTimeframe,
    settings,
    saveSettings,
    indicators,
    fills,
    quote,
    holding,
    venue,
    fundingLeft,
    entryPick,
    clickMode,
    setEntryPick,
    setClickMode,
    chartKey,
    chartWindow,
    candles,
    candleSeconds,
    orders,
    ticket,
    setTicket,
    requestLevel,
    changeExit,
    cancelExit,
    closeFromChart,
    replaceOrder,
    toast,
    tab,
    precision,
    saveLevels,
    confirm,
    adoptToStrategy,
    available,
    wallet,
    unrealized,
    blocks,
    place,
    levelEdit,
    estimateLevel,
    saveLevel,
    setLevelEdit,
    cancelReview,
    setCancelReview,
}: ManualTradingViewProps) => {
    return (
        <div className="flex flex-1 h-full min-h-0 overflow-hidden bg-surface-base text-white">
            <ManualSidebar
                search={search}
                cashAccount={venue.cashAccount}
                connection={connection}
                section={section}
                selected={instrument}
                onSelect={select}
                onWatch={watch}
                onCancelOrder={cancelById}
                onCancelExternal={cancelExternal}
                onReview={() => setTab('review')}
            />
            <div className="flex-1 flex flex-col min-w-0 min-h-0">
                <div className="flex-1 min-h-0 flex">
                    <div className="flex-1 min-w-0 min-h-[300px] relative border-b border-border-subtle bg-surface-base flex flex-col">
                        <div className="shrink-0 z-20 flex justify-between items-center px-5 py-2.5 bg-surface/80 backdrop-blur-md border-b border-border-subtle/50 gap-3 flex-wrap">
                            <div className="flex items-center gap-3 flex-wrap">
                                <span className="font-bold text-white">{instrument || '—'}</span>
                                <ChartTools capabilities={chartData.capabilities} timeframe={timeframe} onTimeframe={setTimeframe} settings={settings} onSettings={saveSettings} unavailable={chartData.mode==='legacy'} calculationError={indicators.error} historyEnabled={fills.enabled} onHistory={fills.toggle} />
                                <span className="text-[11px] text-gray-500 flex gap-3 font-mono">
                                    <span>Mark <span className="text-gray-300">{fmt(quote?.mark_price ?? holding?.mark_price, quote?.price_precision ?? 2)}</span></span>
                                    {!venue.cashAccount && (
                                        <span>Funding <span className="text-gray-300">{quote?.funding_rate == null ? '—' : `${(quote.funding_rate * 100).toFixed(4)}%`}</span>
                                            {fundingLeft != null && ` · ${new Date(fundingLeft).toISOString().slice(11, 19)}`}</span>
                                    )}
                                </span>
                                {quote && quote.strategy_positions.length > 0 && (
                                    <span className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-blue-500/10 text-blue-300 border border-blue-500/20">
                                        {quote.strategy_positions.map(p => `${p.strategy_id} ${p.side === 'long' ? 'L' : 'S'} ${qty(p.amount)}`).join(' · ')}
                                    </span>
                                )}
                                {quote && quote.strategy_positions.length === 0 && quote.declared_by.length > 0 && (
                                    <span className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-blue-500/10 text-blue-300 border border-blue-500/20">{quote.declared_by.join(', ')} (flat)</span>
                                )}
                            </div>
                            <div className="flex items-center gap-3">
                                <span className="text-[10.5px] text-gray-400">{entryPick ? 'New entry' : holding ? `Position #${holding.position_id}` : 'New entry'}</span>
                                <div className="flex items-center bg-gray-800 rounded-lg p-0.5" role="group" aria-label="Chart click sets">
                                    {([['limit', 'Limit', 'text-yellow-300'], ['tp', 'TP', 'text-green-400'], ['sl', 'SL', 'text-red-400']] as const).map(([mode, label, color]) => (
                                        <button key={mode} type="button" aria-pressed={clickMode === mode} onClick={() => { setEntryPick(null); setClickMode(current => current === mode ? null : mode); }} className={`px-2.5 py-0.5 rounded-md text-xs font-medium ${clickMode === mode ? `bg-surface-overlay ${color}` : 'text-gray-500 hover:text-gray-300'}`}>{label}</button>
                                    ))}
                                </div>
                                <span className="text-[10.5px] text-gray-600 max-xl:hidden">· drag line ↕ price · chip ↔ size · Esc cancels · Undo after drop</span>
                                <div className="font-mono text-white text-lg font-bold tabular-nums">{fmt(quote?.price, quote?.price_precision ?? 2)}</div>
                            </div>
                        </div>
                        <div className="flex-1 min-h-0 relative">
                            <div className="absolute top-1 left-3 z-20 text-[10px] text-gray-500 flex gap-2 items-center" role="status" aria-label="Chart status">
                                {chartData.mode==='legacy'?'Indicators and history unavailable on this server':chartData.loadingMore?'Loading older candles…':chartData.page?.has_more===false?'History boundary confirmed':chartData.historyPaused?'No candles in recent windows. Retry older history.':''}
                                {chartData.mode==='legacy'||chartData.mode==='ready'?null:chartData.mode==='loading'?'Loading chart…':<button onClick={chartData.retry}>Retry chart</button>}
                                {chartData.error&&<span className="text-red-300">{chartData.error} <button onClick={chartData.mode==='error'?chartData.retry:()=>void chartData.loadMore()}>Retry</button></span>}
                                {chartData.historyPaused&&<button className="text-blue-300" onClick={()=>void chartData.loadMore()}>Retry history</button>}
                                {fills.enabled&&<span aria-label="Trade history status">
                                    {fills.loading?'Loading trade history…':fills.error?<>{fills.error} <button className="text-blue-300" onClick={fills.retry}>Retry trades</button></>:fills.page?.status==='not-recorded'?'Trade history not recorded':fills.page?`${fills.page.fills.length} fills in chart window`:''}
                                    {fills.page?.truncated&&' · Latest 1,000 fills only; narrow the chart window'}
                                    {!!fills.page?.omitted&&` · ${fills.page.omitted} incomplete records omitted`}
                                </span>}
                                {indicators.loading&&'Recalculating indicators…'}
                                {indicators.error&&<span className="text-red-300">{indicators.error}</span>}
                                {indicators.calculation&&<span title="Uses this calculation origin with up to 5,000 seed candles; recursive values may change after loading history.">{indicators.calculation.status==='ready'?'Indicators':'Insufficient seed history'} · origin {indicators.calculation.calculation_origin?new Date(indicators.calculation.calculation_origin*1000).toISOString().slice(0,16):'—'}</span>}
                            </div>
                            {instrument ? (
                                <ManualChart
                                    key={chartKey}
                                    instrument={instrument}
                                    timeframe={timeframe}
                                    onLoadMore={chartData.mode==='ready'&&!chartData.loadingMore&&!chartData.historyPaused&&!chartData.error&&chartData.page?.has_more!==false?chartData.loadMore:undefined}
                                    onWindow={chartWindow}
                                    calculation={indicators.calculation}
                                    settings={settings}
                                    candles={candles}
                                    candleSeconds={candleSeconds}
                                    fills={fills.enabled ? fills.page?.fills ?? [] : null}
                                    precision={quote?.price_precision ?? 2}
                                    mark={quote?.mark_price ?? holding?.mark_price ?? quote?.price ?? null}
                                    entryLast={quote?.price ?? null}
                                    currency={venue.unit}
                                    cashAccount={venue.cashAccount}
                                    holding={holding}
                                    orders={orders}
                                    ticket={ticket}
                                    onTicket={setTicket}
                                    clickMode={clickMode}
                                    onClickMode={mode => { setClickMode(mode); if (mode == null) setEntryPick(null); }}
                                    onLevel={requestLevel}
                                    onExit={changeExit}
                                    onCancelExit={level=>{if(holding)cancelExit(holding,level);}}
                                    onClosePosition={closeFromChart}
                                    onOrder={replaceOrder}
                                />
                            ) : <div className="h-full grid place-items-center text-gray-600 text-sm">Search a symbol to trade</div>}
                        </div>
                        {toast.element}
                    </div>
                </div>
                <ManualTabs
                    venue={venue}
                    readHistory={readHistory}
                    readOrders={readOrders}
                    readQuote={readQuote}
                    readRisk={readRisk}
                    connection={connection}
                    section={section}
                    tab={tab}
                    onTab={setTab}
                    precision={precision}
                    onSelect={select}
                    onReduce={reduce}
                    onClose={close}
                    onRelease={release}
                    onSaveLevels={saveLevels}
                    onCancelExit={cancelExit}
                    onCancelOrder={cancelOrder}
                    onCancelExternal={cancelExternal}
                    onAdopt={adopt}
                    onAdoptToStrategy={(symbol, residual) => { void adoptToStrategy(symbol, residual); }}
                />
            </div>
            <OrderTicket
                venue={venue}
                instrument={instrument}
                ticket={ticket}
                onChange={next => { setTicket(next); setClickMode(null); setEntryPick(null); }}
                onPickLevel={(role, index) => {
                    const cancel = entryPick?.index === index && clickMode === role;
                    setEntryPick(cancel ? null : { role, index });
                    setClickMode(cancel ? null : role);
                }}
                quote={quote}
                available={available}
                wallet={wallet}
                equity={wallet != null && unrealized != null ? wallet + unrealized : null}
                marginPolicy={section.account?.margin_policy ?? null}
                blocks={blocks}
                onPlace={side => { void place(side); }}
                sending={commands.sending('order')}
                failure={commands.failure('order')}
            />
            {confirm.element}
            {levelEdit && <ExitLevelDialog edit={levelEdit} quantity={levelEdit.target.kind === 'position' ? holding?.amount ?? 0 : figures(ticket, quote?.price ?? null, available).quantity} precision={precision(instrument)} estimate={estimateLevel} currency={venue.unit} onSave={saveLevel} onClose={() => setLevelEdit(null)} />}
            {cancelReview && <CancelOrderDialog key={cancelReview.key} target={cancelReview} onClose={() => setCancelReview(null)} />}
            <CommandErrors failures={commands.failures('adopt:', 'cancel:', 'cancel-exit:', 'close:', 'watch:', 'level:')} onDismiss={commands.clear} />
        </div>
    );
};/** The latest refusal of a command sent from a list or a dialog that has gone, until dismissed. */
const CommandErrors = ({ failures, onDismiss }: { failures: { key: string; message: string }[]; onDismiss: (key: string) => void }) => {
    const latest = failures.at(-1);
    if (!latest) return null;
    return (
        <div role="alert" className="fixed right-6 bottom-6 z-50 max-w-sm flex items-start gap-2 text-xs px-3 py-2 rounded-lg border bg-red-500/15 text-red-200 border-red-500/30">
            <span>{latest.message}{failures.length > 1 ? ` (+${failures.length - 1} more)` : ''}</span>
            <button type="button" aria-label="Dismiss" onClick={() => onDismiss(latest.key)} className="text-red-300/70 hover:text-white">×</button>
        </div>
    );
};
