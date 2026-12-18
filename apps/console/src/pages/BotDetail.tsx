import { ReferenceSummary } from '../components/ReferenceSummary';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import { useBotStore } from '../store/botStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import { Play, Square, AlertTriangle, X, Radio, Ban, HandCoins, ArrowUpRight } from 'lucide-react';
import clsx from 'clsx';
import { DndContext, closestCenter, PointerSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { SortableContext, verticalListSortingStrategy, arrayMove } from '@dnd-kit/sortable';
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
import { useConnectionStore } from '../store/connectionStore';
import { getErrorCode } from '../utils/errors';
import { useExchangeStream } from '../hooks/useExchangeStream';
import { CommandFailure } from '../components/CommandFailure';
import { commandKey, failureOf, isPending } from '../utils/commands';
import { usePolling } from '../hooks/usePolling';
import { blockEntries, getBalance, getEntryBlocks, getManualQuote, getRiskStatus, getRiskStatusByConfig, getTrades, INITIAL_CANDLE_LIMIT, liftEntryBlock, type EntryBlockInput } from '../services/api';
import type { TradeHistory, AccountBalance, RiskStatus, RiskReferenceTrade, EntryBlock, Candle, Position, GridOrder } from '../types';
import { getErrorMessage } from '../utils/errors';
import { pricePrecisionOf } from '../utils/candles';
import { ChartLegend } from '../components/charts/ChartLegend';
import { TradePopover } from '../components/TradePopover';

// The endpoint answers for every strategy and this screen reads one, so it is
// asked slowly. The screen's own state moves through the 5-second detail poll.
const RISK_STATUS_POLL_MS = 30_000;

// A generous but finite cap for a period-bounded trades request, never 0
// ("unbounded"). A server too old to know `start`/`end` ignores them and
// answers `limit` from its own full ledger for the pair -- `limit=0` there
// means "everything", which is exactly the unbounded first-load C6 was
// built to avoid, and every live bot is still that old server today.
const TRADES_PERIOD_LIMIT = 2000;

// One scroll-back page, and the lead the chart keeps ahead of a scroll: the
// next page is asked for once less than a page is left to the left, so it
// arrives while the one before it is still being looked at. A page of 2,500
// bars took 0.3-0.4s longer to answer than one of 1,000 on the live bots --
// two and a half times the drag for a third more wait. The server caps a
// period at 5,000.
const HISTORY_PAGE_BARS = 2500;
const EMPTY_POSITIONS: Position[] = [];
const EMPTY_GRID_ORDERS: GridOrder[] = [];
const EMPTY_CANDLES: Candle[] = [];

const botKey = (bot: { pair: string; config_name: string }) => `${bot.pair}::${bot.config_name}`;

const hasTaggedPositionForPair = (positions: { pair: string; strategy_id?: string | null }[], pair: string) =>
    positions.some(p => p.pair === pair && p.strategy_id);

const positionForStrategy = <T extends { pair: string; strategy_id?: string | null }>(
    positions: T[],
    pair: string,
    configName?: string,
): T | null => {
    const pairHasTagged = hasTaggedPositionForPair(positions, pair);
    return positions.find(p => {
        if (p.pair !== pair) return false;
        if (!configName || !pairHasTagged) return true;
        return p.strategy_id === configName;
    }) ?? null;
};

export const BotDetail = () => {
    const { connectionId, pair } = useParams<{ connectionId: string; pair: string }>();
    const [searchParams] = useSearchParams();
    const selectedConfig = searchParams.get('config') ?? undefined;
    const selectionKey = `${connectionId ?? ''}:${pair ?? ''}:${selectedConfig ?? ''}`;
    const navigate = useNavigate();
    const {
        bots, fetchBots,
        selectedBotDetail: loadedDetail, selectedBotCandles: loadedCandles, selectedBotConnectionId,
        connectionStatuses, streamStatuses: allStreamStatuses,
        accountData, globalTrades, globalTradesConnectionId, fetchGlobalData, fetchGlobalTrades,
        selectBot, refreshBot, cancelInflight, fetchOlderCandles,
        startBot, stopBot, closePosition, cancelPairOrders, cancelOrder, cancelGridOrders, closeAllPositions,
        manualEntry, manualAdd, manualReduce,
        error, clearError, isLoading, commands
    } = useBotStore();

    const connection = useConnectionStore(state => state.connections.find(c => c.id === connectionId));
    const account = connection && accountData.get(connection);
    const globalPositions = account?.positions ?? EMPTY_POSITIONS;
    const globalGridOrders = account?.gridOrders ?? EMPTY_GRID_ORDERS;
    const selectedBotDetail = selectedBotConnectionId === connectionId ? loadedDetail : null;
    const selectedBotCandles = selectedBotConnectionId === connectionId ? loadedCandles : EMPTY_CANDLES;

    const connStatus = connectionId ? connectionStatuses[connectionId] : undefined;
    const isDisconnected = connStatus?.status === 'error';

    // The full loaded candle window, read without making callbacks below
    // depend on it directly -- `selectedBotCandles` changes on every 5s poll
    // and every scroll-back page, and a dependency on it would re-trigger
    // those callbacks' own effects that often.
    const selectedBotCandlesRef = useRef(selectedBotCandles);
    useEffect(() => { selectedBotCandlesRef.current = selectedBotCandles; }, [selectedBotCandles]);

    const [activeTab, setActiveTab] = useState<'positions' | 'grid' | 'blocks' | 'history'>('positions');
    // `signal` leaves the operator's own orders off the chart, to compare the strategy with its backtest.
    const [tradeOrigin, setTradeOrigin] = useState<'all' | 'signal'>('all');
    const [selectedTrade, setSelectedTrade] = useState<TradeHistory | null>(null);
    const [chartPopover, setChartPopover] = useState<{ type: 'live'; trade: TradeHistory; x: number; y: number } | { type: 'bt'; trade: RiskReferenceTrade; x: number; y: number } | null>(null);
    const [referenceState, setReferenceState] = useState<{
        key: string;
        mode: ReferenceMode;
        trades: RiskReferenceTrade[];
    }>({ key: selectionKey, mode: 'none', trades: [] });
    const [diffOnly, setDiffOnly] = useState(false);

    // Lazy-loaded reference trade cache, scoped to the selected connection/pair/config.
    const refTradeCache = useRef<{
        key: string;
        trades: Partial<Record<'step1', RiskReferenceTrade[]>>;
    }>({ key: selectionKey, trades: {} });
    const referenceRequestId = useRef(0);

    // Fetch bot list once if empty
    useEffect(() => {
        if (bots.length !== 0) return;
        const timer = setTimeout(() => { void fetchBots(); }, 0);
        return () => clearTimeout(timer);
    }, [bots.length, fetchBots]);

    // Pair trades supply chart markers; account-wide history is loaded by its tab.
    const [tradesLimitState, setTradesLimitState] = useState({ key: selectionKey, value: 100 });
    const tradesLimit = tradesLimitState.key === selectionKey ? tradesLimitState.value : 100;
    const setTradesLimit = (value: number) => setTradesLimitState({ key: selectionKey, value });
    const selectedTradesKey = selectionKey;
    const [selectedTradesState, setSelectedTradesState] = useState<{ key: string; trades: TradeHistory[] }>({
        key: selectedTradesKey,
        trades: [],
    });
    const selectedPairTrades = useMemo(
        () => selectedTradesState.key === selectedTradesKey ? selectedTradesState.trades : [],
        [selectedTradesState, selectedTradesKey],
    );
    const selectedTradesAbortRef = useRef<AbortController | null>(null);

    // The screen loads in two waves. A browser opens at most six connections
    // to one bot, and opening this screen used to ask for ten things at once:
    // the positions on the chart waited behind a balance and an entry-block
    // list (0.3s asked alone, 1.2s on the screen), all of it sharing the line
    // the candles were coming down. The first wave is what the chart and the
    // position on it are drawn from; the rest waits until both have answered.
    // Kept per connection, so switching pairs within one bot does not restart
    // its pollers. A wave a later selection has replaced does not report.
    const [chartLoaded, setChartLoaded] = useState<{ connectionId: string; pair: string; config?: string } | null>(null);
    const [positionsLoaded, setPositionsLoaded] = useState<string | null>(null);

    useEffect(() => {
        if (!connectionId || !pair) return;
        let current = true;
        const timer = setTimeout(() => {
            void selectBot(connectionId, pair, selectedConfig).finally(() => {
                if (current) setChartLoaded({ connectionId, pair, config: selectedConfig });
            });
        }, 0);
        return () => { current = false; clearTimeout(timer); cancelInflight(); };
    }, [connectionId, pair, selectedConfig, selectBot, cancelInflight]);

    useEffect(() => {
        if (!connection) return;
        let current = true;
        const timer = setTimeout(() => {
            void fetchGlobalData(connection.id).finally(() => {
                if (current) setPositionsLoaded(connection.id);
            });
        }, 0);
        return () => { current = false; clearTimeout(timer); };
    }, [connection, fetchGlobalData]);

    useEffect(() => {
        if (connectionId && activeTab === 'history') {
            fetchGlobalTrades(connectionId, tradesLimit);
        }
    }, [connectionId, activeTab, tradesLimit, fetchGlobalTrades]);

    // Real-time price from exchange WebSocket
    const wsExchange = selectedBotDetail?.status.exchange;
    const wsTimeframe = selectedBotDetail?.status.timeframe;
    const useBrowserPriceStream = wsExchange === 'kis' || wsExchange === 'binance' || wsExchange === 'bybit';
    const { price: wsPrice, kline: streamLiveKline } = useExchangeStream(
        useBrowserPriceStream ? wsExchange : undefined,
        pair,
        wsTimeframe,
        connection?.url,
        connection?.username,
        connection?.password,
        selectedBotCandles[selectedBotCandles.length - 1] ?? null,
        selectedBotDetail?.status.current_price ?? null,
        selectedBotDetail?.status.is_running ?? false,
    );
    const liveKline = streamLiveKline;
    const secondWave = !!connection && chartLoaded?.connectionId === connection.id && positionsLoaded === connection.id;
    const secondWaveForPair = secondWave && chartLoaded?.pair === pair;
    const chartLoadedHere = chartLoaded?.connectionId === connectionId && chartLoaded?.pair === pair
        && chartLoaded?.config === selectedConfig;
    // When this pair's window has had the rest of its opening bars laid in front.
    const [filled, setFilled] = useState<{ connectionId: string; pair: string } | null>(null);
    const filledHere = filled?.connectionId === connectionId && filled?.pair === pair;

    const fetchSelectedTrades = useCallback(async () => {
        if (!connection || !pair) return;
        // Bounded to the whole candle window currently on screen, not just a
        // fixed recent count: the window already reaches back over whatever
        // a scroll has prepended, so re-asking for exactly that range both
        // picks up more than a fixed cap's worth of trades when the window
        // holds that many and re-covers any older trades a scroll already
        // brought in -- a later re-fetch (position changed, etc.) replacing
        // the whole state is no longer a way to lose them.
        //
        // Nothing is asked before a window exists: on first entry, or a pair
        // switch with no cached candles, this runs before the candle load
        // resolves, and a period-less request here is the pair-wide one C6
        // was built to remove. The effect below re-triggers once a window
        // (`selectedBotCandles.length > 0`) appears.
        const candles = selectedBotCandlesRef.current;
        if (candles.length === 0) return;
        selectedTradesAbortRef.current?.abort();
        const controller = new AbortController();
        selectedTradesAbortRef.current = controller;
        const windowStart = candles[0].time;
        const windowEnd = candles[candles.length - 1].time + 1;
        try {
            const trades = await getTrades(connection, pair, TRADES_PERIOD_LIMIT, selectedConfig, controller.signal, windowStart, windowEnd);
            if (!controller.signal.aborted) {
                setSelectedTradesState({ key: selectedTradesKey, trades });
            }
        } catch (err) {
            const code = getErrorCode(err);
            if (!controller.signal.aborted && code !== 'ERR_CANCELED') {
                console.error('Failed to fetch selected trades', err);
            }
        }
    }, [connection, pair, selectedConfig, selectedTradesKey]);

    // Load marker trades on selection changes and refresh after position changes.
    const selectedPairPositionCount = globalPositions.filter(position => position.pair === pair).length;
    // Flips false -> true once, the moment a window first exists for this
    // selection (cached candles count too) -- re-running this effect so the
    // request `fetchSelectedTrades` skipped while there was nothing to bound
    // it to runs again now that there is.
    const hasBotCandles = selectedBotCandles.length > 0;
    useEffect(() => {
        if (!connection || !pair) return;
        const timer = setTimeout(() => { void fetchSelectedTrades(); }, 0);
        return () => {
            clearTimeout(timer);
            selectedTradesAbortRef.current?.abort();
            selectedTradesAbortRef.current = null;
        };
    }, [connection, pair, selectedConfig, selectedTradesKey, selectedPairPositionCount, hasBotCandles, fetchSelectedTrades]);

    // Slow polling: detail + candles + positions/grid (5s, completion-based)
    const pollDetail = useCallback(async () => {
        if (!connectionId || !pair) return;
        const tasks = [
            refreshBot(connectionId, pair, selectedConfig),
            fetchGlobalData(connectionId),
        ];
        if (activeTab === 'history') {
            tasks.push(fetchSelectedTrades());
            tasks.push(fetchGlobalTrades(connectionId, tradesLimit));
        }
        await Promise.all(tasks);
    }, [connectionId, pair, selectedConfig, refreshBot, fetchGlobalData, activeTab, fetchSelectedTrades, fetchGlobalTrades, tradesLimit]);
    usePolling(pollDetail, 5000, !!connectionId && !!pair);


    // Hooks must be called before any early return
    const currentPair = selectedBotDetail?.status.pair;
    const configName = selectedBotDetail?.status.config_name;
    const operatorTrades = useMemo(() => selectedPairTrades.filter(t => t.entry_origin === 'operator'), [selectedPairTrades]);
    const chartTrades = useMemo(
        () => tradeOrigin === 'signal' ? selectedPairTrades.filter(t => t.entry_origin !== 'operator') : selectedPairTrades,
        [selectedPairTrades, tradeOrigin],
    );
    const visibleGlobalTrades = connectionId && globalTradesConnectionId === connectionId ? globalTrades : [];
    const chartGridOrders = useMemo(() => currentPair ? globalGridOrders.filter(o => o.pair === currentPair) : [], [globalGridOrders, currentPair]);
    const selectedGlobalPosition = useMemo(
        () => currentPair ? positionForStrategy(globalPositions, currentPair, configName) : null,
        [globalPositions, currentPair, configName],
    );

    const { botOrder, setBotOrder } = useBotPreferencesStore();

    const sensors = useSensors(
        useSensor(PointerSensor, { activationConstraint: { distance: 5 } })
    );

    const connectionBots = useMemo(() => {
        const filtered = connectionId ? bots.filter(b => b.connectionId === connectionId) : bots;
        if (!connectionId || !botOrder[connectionId]) return filtered;

        const orderMap = new Map(botOrder[connectionId].map((id, i) => [id, i]));
        return [...filtered].sort((a, b) => {
            const idxA = orderMap.get(botKey(a)) ?? Infinity;
            const idxB = orderMap.get(botKey(b)) ?? Infinity;
            return idxA - idxB;
        });
    }, [bots, connectionId, botOrder]);

    const handleDragEnd = useCallback((event: DragEndEvent) => {
        const { active, over } = event;
        if (!over || active.id === over.id || !connectionId) return;

        const oldIndex = connectionBots.findIndex(b => botKey(b) === active.id);
        const newIndex = connectionBots.findIndex(b => botKey(b) === over.id);
        if (oldIndex === -1 || newIndex === -1) return;

        const reordered = arrayMove(connectionBots.map(botKey), oldIndex, newIndex);
        setBotOrder(connectionId, reordered);
    }, [connectionBots, connectionId, setBotOrder]);

    // Fetch account balance for position allocation chart
    const [accountBalance, setAccountBalance] = useState<AccountBalance | null>(null);
    const streamStatuses = useMemo(() => connectionId ? allStreamStatuses[connectionId] ?? [] : [], [allStreamStatuses, connectionId]);
    const [expandedStream, setExpandedStream] = useState<string | null>(null);

    const fetchBalance = useCallback(async () => {
        if (!connection) return;
        try {
            const balance = await getBalance(connection);
            setAccountBalance(balance);
        } catch { /* ignore - balance display is non-critical */ }
    }, [connection]);

    usePolling(fetchBalance, 10000, secondWave, true);

    // Fetch all risk statuses (config별 매칭용, AbortController로 언마운트 시 취소)
    const [allRiskStatuses, setAllRiskStatuses] = useState<RiskStatus[]>([]);
    const riskAbortRef = useRef<AbortController | null>(null);
    const fetchRiskStatuses = useCallback(async () => {
        if (!connection) return;
        riskAbortRef.current?.abort();
        const controller = new AbortController();
        riskAbortRef.current = controller;
        try {
            const statuses = await getRiskStatus(connection, controller.signal);
            if (!controller.signal.aborted) setAllRiskStatuses(statuses);
        } catch { /* non-critical */ }
    }, [connection]);
    usePolling(fetchRiskStatuses, RISK_STATUS_POLL_MS, secondWave, true);
    useEffect(() => () => { riskAbortRef.current?.abort(); }, []);

    // Entry blocks: the history, so the tab can show what ended too.
    const [entryBlocks, setEntryBlocks] = useState<EntryBlock[]>([]);
    const fetchEntryBlocks = useCallback(async () => {
        if (!connection) return;
        try {
            setEntryBlocks(await getEntryBlocks(connection));
        } catch { /* an older bot has no blocks to show */ }
    }, [connection]);
    usePolling(fetchEntryBlocks, 10_000, secondWave, true);
    const [blockModal, setBlockModal] = useState(false);
    const [blockCommand, setBlockCommand] = useState<{ key: string; failure: string | null; sending: boolean } | null>(null);
    const runBlockCommand = useCallback(async (key: string, command: () => Promise<unknown>) => {
        setBlockCommand({ key, failure: null, sending: true });
        try {
            await command();
            setBlockCommand(null);
            return true;
        } catch (err) {
            setBlockCommand({ key, failure: getErrorMessage(err, 'Command failed.'), sending: false });
            return false;
        } finally {
            await fetchEntryBlocks();
        }
    }, [fetchEntryBlocks]);
    const saveBlock = (block: EntryBlockInput) => {
        if (!connection) return;
        void runBlockCommand('new', () => blockEntries(connection, block)).then(ok => {
            if (ok) { setBlockModal(false); setActiveTab('blocks'); }
        });
    };
    const liftBlock = (block: EntryBlock) => {
        if (!connection) return;
        void runBlockCommand(`lift:${block.block_id}`, () => liftEntryBlock(connection, block.block_id));
    };

    // The leverage the strategy holds this symbol at: an operator order in its name cannot choose another.
    // The detail states it; a server older than that is asked for the venue's quote instead, which is
    // a venue request per pair opened.
    const bindingInDetail = !!selectedBotDetail && selectedBotDetail.leverage_binding !== undefined;
    const [strategyLeverage, setStrategyLeverage] = useState<{ key: string; leverage: number | null }>({ key: '', leverage: null });
    useEffect(() => {
        // After the window's fill too: the second wave and the fill already
        // hold six connections between them.
        if (!connection || !pair || !secondWaveForPair || !filledHere || bindingInDetail) return;
        const controller = new AbortController();
        getManualQuote(connection, pair, controller.signal)
            .then(quote => setStrategyLeverage({ key: `${connection.id}:${pair}`, leverage: quote.leverage }))
            .catch(() => { /* shown as "strategy" until known */ });
        return () => controller.abort();
    }, [connection, pair, secondWaveForPair, filledHere, bindingInDetail]);

    // 선택된 봇의 risk status
    const riskStatus = useMemo(
        () => allRiskStatuses.find(rs => rs.strategy_id === configName) ?? null,
        [allRiskStatuses, configName],
    );

    const referenceKey = `${selectionKey}:${riskStatus?.ref_generated_at ?? ''}:${riskStatus?.availability?.reference ?? ''}`;
    const referenceAvailable = riskStatus?.availability?.reference === 'available';
    const referenceMode = referenceAvailable && referenceState.key === referenceKey ? referenceState.mode : 'none';
    const referenceTrades = referenceAvailable && referenceState.key === referenceKey ? referenceState.trades : [];

    // Scope cached overlays to the accepted artifact, including its generation time.
    const handleReferenceModeChange = useCallback(async (mode: ReferenceMode) => {
        const requestId = ++referenceRequestId.current;
        if (mode === 'none') {
            setReferenceState({ key: referenceKey, mode, trades: [] });
            return;
        }
        const step = 'step1';
        if (refTradeCache.current.key !== referenceKey) {
            refTradeCache.current = { key: referenceKey, trades: {} };
        }
        const cached = refTradeCache.current.trades[step];
        if (cached) {
            setReferenceState({ key: referenceKey, mode, trades: cached });
            return;
        }
        if (!connection || !configName) return;
        try {
            // Bounded to the window already on screen, not the whole pair: a
            // pair's full backtest trade list is the request C6 removed.
            const rs = await getRiskStatusByConfig(
                connection, configName, pair, step, undefined,
                selectedBotCandles[0]?.time,
                selectedBotCandles.length ? selectedBotCandles[selectedBotCandles.length - 1].time + 1 : undefined,
            );
            if (refTradeCache.current.key !== referenceKey || referenceRequestId.current !== requestId) return;
            setAllRiskStatuses(previous => previous.map(status => status.strategy_id === configName ? rs : status));
            const key = `${selectionKey}:${rs.ref_generated_at ?? ''}:${rs.availability?.reference ?? ''}`;
            if (rs.availability?.reference !== 'available') {
                setReferenceState({ key, mode: 'none', trades: [] });
                return;
            }
            const trades = rs.vanilla_trades ?? [];
            refTradeCache.current = { key, trades: { ...(refTradeCache.current.key === key ? refTradeCache.current.trades : {}), [step]: trades } };
            setReferenceState({ key, mode, trades });
        } catch { /* non-critical: leave referenceTrades empty */ }
    }, [connection, configName, pair, selectionKey, referenceKey, selectedBotCandles]);

    // C6: one scroll-back page of candles, real trades and (if a reference
    // mode is on) backtest trades, bundled under one abort and one retry
    // chain. Candles live in the store; trades are this screen's own state,
    // same as the rest of this file already splits them.
    const olderAbortRef = useRef<AbortController | null>(null);
    const olderStateRef = useRef<{ key: string; fetching: boolean; exhausted: boolean }>({
        key: selectionKey, fetching: false, exhausted: false,
    });
    // A different selection cancels the whole in-flight bundle (candles +
    // both trade fetches share this one controller), matching selectBot's
    // own cancelInflight() just above for the detail/candle request.
    useEffect(() => () => { olderAbortRef.current?.abort(); }, [connectionId, pair, selectedConfig]);

    const fetchOlderSelectedTrades = useCallback(async (start: number, end: number, signal: AbortSignal) => {
        if (!connection || !pair) return;
        try {
            const older = await getTrades(connection, pair, TRADES_PERIOD_LIMIT, selectedConfig, signal, start, end);
            if (signal.aborted) return;
            setSelectedTradesState(current => {
                if (current.key !== selectedTradesKey) return current;
                const known = new Set(current.trades.map(t => t.trade_id));
                const additions = older.filter(t => !known.has(t.trade_id));
                return additions.length === 0 ? current : { key: selectedTradesKey, trades: [...additions, ...current.trades] };
            });
        } catch (err) {
            const code = getErrorCode(err);
            if (!signal.aborted && code !== 'ERR_CANCELED') console.error('Failed to fetch older trades', err);
        }
    }, [connection, pair, selectedConfig, selectedTradesKey]);

    const fetchOlderReferenceTrades = useCallback(async (start: number, end: number, signal: AbortSignal) => {
        if (!connection || !configName || referenceMode === 'none') return;
        const step = 'step1';
        try {
            const rs = await getRiskStatusByConfig(connection, configName, pair, step, signal, start, end);
            if (signal.aborted || refTradeCache.current.key !== referenceKey) return;
            const older = rs.vanilla_trades ?? [];
            const existing = refTradeCache.current.trades[step] ?? [];
            const identity = (t: RiskReferenceTrade) => `${t.entry_date}|${t.pair}|${t.side}`;
            const seen = new Set(existing.map(identity));
            const additions = older.filter(t => !seen.has(identity(t)));
            if (additions.length === 0) return;
            const merged = [...additions, ...existing];
            refTradeCache.current = { key: referenceKey, trades: { ...refTradeCache.current.trades, [step]: merged } };
            setReferenceState(current => current.key === referenceKey ? { ...current, trades: merged } : current);
        } catch (err) {
            const code = getErrorCode(err);
            if (!signal.aborted && code !== 'ERR_CANCELED') console.error('Failed to fetch older reference trades', err);
        }
    }, [connection, configName, pair, referenceMode, referenceKey]);

    // Chained up to two periods: a symbol that only started trading partway
    // through a page's span answers one empty period honestly, and the page
    // before it is the one that actually tells "no more" from "not yet here".
    const MAX_EMPTY_PERIODS = 2;
    const loadOlderHistory = useCallback((bars: number): Promise<void> => {
        if (!connectionId || !pair || selectedBotCandles.length < 2) return Promise.resolve();
        const state = olderStateRef.current;
        if (state.key !== selectionKey) {
            olderStateRef.current = { key: selectionKey, fetching: false, exhausted: false };
        } else if (state.fetching || state.exhausted) {
            return Promise.resolve();
        }
        olderStateRef.current = { ...olderStateRef.current, fetching: true };
        olderAbortRef.current?.abort();
        const controller = new AbortController();
        olderAbortRef.current = controller;

        return (async () => {
            const barSeconds = selectedBotCandles[1].time - selectedBotCandles[0].time;
            let cursor = selectedBotCandles[0].time;
            let progressed = false;
            let failed = false;
            try {
                for (let attempt = 0; attempt < MAX_EMPTY_PERIODS && !progressed; attempt++) {
                    const start = cursor - barSeconds * bars;
                    const end = cursor;
                    let added: boolean;
                    try {
                        [added] = await Promise.all([
                            fetchOlderCandles(connectionId, pair, selectedConfig, start, end, controller.signal),
                            fetchOlderSelectedTrades(start, end, controller.signal),
                            fetchOlderReferenceTrades(start, end, controller.signal),
                        ]);
                    } catch (err) {
                        // A real failure (timeout, 5xx) is not "this period is
                        // empty": it must not count toward the end-of-history
                        // verdict below, or a transient error would stop this
                        // selection's scroll for good.
                        if (!controller.signal.aborted) {
                            const code = getErrorCode(err);
                            if (code !== 'ERR_CANCELED') console.error('Failed to fetch older history', err);
                        }
                        failed = true;
                        break;
                    }
                    if (controller.signal.aborted) return;
                    progressed = added;
                    cursor = start;
                }
            } finally {
                // Only the attempt still current writes a verdict: one a
                // newer call (same key revisited, or this selection's own
                // retry) has already superseded leaves that newer attempt's
                // state alone, and one cancelled by switching away clears its
                // own `fetching` without claiming an end-of-history verdict
                // it never actually reached.
                const isCurrent = olderAbortRef.current === controller;
                if (isCurrent) olderAbortRef.current = null;
                if (isCurrent) {
                    olderStateRef.current = {
                        key: selectionKey,
                        fetching: false,
                        exhausted: controller.signal.aborted || failed ? false : !progressed,
                    };
                }
            }
        })();
    }, [
        connectionId, pair, selectedConfig, selectionKey, selectedBotCandles,
        fetchOlderCandles, fetchOlderSelectedTrades, fetchOlderReferenceTrades,
    ]);
    const handleNearHistoryStart = useCallback(() => { void loadOlderHistory(HISTORY_PAGE_BARS); }, [loadOlderHistory]);

    // The chart opens on a short window (`FIRST_PAINT_CANDLE_LIMIT`), so a
    // first look is not waiting for hundreds of KB of bars nobody sees yet;
    // the rest of the window it opens with is laid in front of it right
    // after, with its trades, the way a scroll-back page is. Once per
    // selection, after this selection's own first wave has answered -- the
    // bars on screen are its own by then, not the previous pair's.
    const fillRequestedRef = useRef<string | null>(null);
    useEffect(() => {
        if (!connectionId || !pair || !chartLoadedHere || fillRequestedRef.current === selectionKey) return;
        fillRequestedRef.current = selectionKey;
        const missing = INITIAL_CANDLE_LIMIT - selectedBotCandles.length;
        const filling = missing > 0 ? loadOlderHistory(missing) : Promise.resolve();
        void filling.finally(() => setFilled({ connectionId, pair }));
    }, [connectionId, pair, chartLoadedHere, selectionKey, selectedBotCandles.length, loadOlderHistory]);

    const starting = isPending(commands, commandKey.start);
    const stopping = isPending(commands, commandKey.stop);
    const cancellingPairOrders = isPending(commands, commandKey.cancelPairOrders(pair ?? '', configName));

    // Use WS price with fallback to detail's price from REST. Kept available
    // even while the body is loading, since the GLOBAL VIEW tab panel below
    // (which stays on screen during a switch) uses it too.
    const livePrice = wsPrice ?? selectedBotDetail?.status.current_price ?? null;
    const candlePrecision = useMemo(() => pricePrecisionOf(selectedBotCandles), [selectedBotCandles]);
    const loadingLabel = !isLoading && error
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
    const blocksHere = currentPair && configName ? activeBlocks(entryBlocks, configName, currentPair) : [];
    const operatorBlocked = currentPair && configName ? activeBlocks(entryBlocks, configName, currentPair, true).length > 0 : false;
    const botWideBlock = entryBlocks.some(b => b.status === 'active' && b.scope === 'bot');
    const leverageHere = selectedGlobalPosition?.leverage
        ?? (bindingInDetail
            ? selectedBotDetail?.leverage_binding?.leverage ?? null
            : connection && strategyLeverage.key === `${connection.id}:${pair}` ? strategyLeverage.leverage : null);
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
                {(isDisconnected || error) && (
                    <div className="flex items-center justify-between px-4 py-2 bg-red-500/10 border-b border-red-500/20 text-red-400 text-sm shrink-0 animate-fade-in">
                        <div className="flex items-center gap-2">
                            <AlertTriangle className="w-4 h-4 shrink-0" />
                            <span>{isDisconnected ? `Connection lost: ${connStatus?.error}` : error}</span>
                        </div>
                        {error && !isDisconnected && (
                            <button onClick={clearError} className="text-red-400/60 hover:text-red-300 text-xs ml-4 transition-colors">
                                Dismiss
                            </button>
                        )}
                    </div>
                )}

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
                                        historyLeadBars={HISTORY_PAGE_BARS}
                                        guideLines={guideLines}
                                    />
                                ) : (
                                    <div className="h-full flex items-center justify-center text-gray-600">
                                        Loading Chart...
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
                                        {selectedBotDetail ? (
                                            <>
                                                <SignalBar signal={signal} timeframe={selectedBotDetail.status.timeframe} />
                                                <StrategyOrderPanel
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
                                    <PositionTable
                                        positions={globalPositions}
                                        onClosePosition={(p, strategyId) => connectionId && closePosition(connectionId, p, strategyId)}
                                        onCloseAll={() => connectionId && closeAllPositions(connectionId)}
                                        commands={commands}
                                    />
                                </div>
                                {globalPositions.length > 0 && (
                                    <PositionAllocationChart
                                        positions={globalPositions}
                                        accountBalance={accountBalance}
                                    />
                                )}
                            </div>
                        )}
                        {activeTab === 'grid' && (
                            <GridOrderTable
                                orders={globalGridOrders}
                                onCancelOrder={(p, orderId) => connectionId && cancelOrder(connectionId, p, { order_id: orderId })}
                                onCancelAll={() => {
                                    if (!connectionId) return;
                                    cancelGridOrders(connectionId);
                                }}
                                commands={commands}
                            />
                        )}
                        {activeTab === 'blocks' && (
                            <EntryBlocksTable
                                blocks={entryBlocks}
                                onNew={() => { setBlockCommand(null); setBlockModal(true); }}
                                onLift={liftBlock}
                                pending={id => !!blockCommand?.sending && blockCommand.key === `lift:${id}`}
                            />
                        )}
                        {activeTab === 'history' && (
                            <TradeHistoryTable
                                trades={visibleGlobalTrades}
                                hasMore={tradesLimit > 0 && visibleGlobalTrades.length >= tradesLimit}
                                onLoadAll={() => setTradesLimit(0)}
                            />
                        )}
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
                <TradeDetailModal trade={selectedTrade} onClose={() => setSelectedTrade(null)} />
            )}

            {/* Chart Trade Popover (live + BT 공통) */}
            {chartPopover && (
                <TradePopover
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
