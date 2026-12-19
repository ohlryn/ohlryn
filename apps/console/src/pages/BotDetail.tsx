import { useVenue } from '../hooks/useVenue';
import { botKey, positionForStrategy } from '../utils/botSelection';
import { BotDetailView } from './BotDetailView';
import { useScopedQuery } from '../hooks/useScopedQuery';
import { detailKey } from '../utils/botRoute';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import { useBotStore } from '../store/botStore';
import { useBotPreferencesStore } from '../store/botPreferencesStore';
import { PointerSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { arrayMove } from '@dnd-kit/sortable';
import type { ReferenceMode } from '../components/TradingChart';
import { useConnectionStore } from '../store/connectionStore';
import { getErrorCode } from '../utils/errors';
import { useExchangeStream } from '../hooks/useExchangeStream';
import { commandKey, isPending } from '../utils/commands';
import { usePolling } from '../hooks/usePolling';
import { blockEntries, getBalance, getEntryBlocks, getManualQuote, getRiskStatus, getRiskStatusByConfig, getTrades, INITIAL_CANDLE_LIMIT, liftEntryBlock, type EntryBlockInput } from '../services/api';
import type { TradeHistory, RiskReferenceTrade, EntryBlock, Candle, Position, GridOrder } from '../types';
import { getErrorMessage } from '../utils/errors';
import { pricePrecisionOf } from '../utils/candles';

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
const EMPTY_TRADES: TradeHistory[] = [];
const EMPTY_BLOCKS: EntryBlock[] = [];

export const BotDetail = () => {
    const { connectionId, pair } = useParams<{ connectionId: string; pair: string }>();
    const [searchParams] = useSearchParams();
    const selectedConfig = searchParams.get('config') ?? undefined;
    const selectionKey = detailKey(connectionId ?? '', pair ?? '', selectedConfig);
    const navigate = useNavigate();
    const venue = useVenue(connectionId);
    const {
        bots, fetchBots,
        selectedBotDetail: loadedDetail, selectedBotCandles: loadedCandles, detailSelection, detailQuery, candleQuery,
        connectionStatuses, streamStatuses: allStreamStatuses,
        accountData, fetchGlobalData, fetchGlobalTrades,
        selectBot, refreshBot, cancelInflight, fetchOlderCandles,
        startBot, stopBot, closePosition, cancelPairOrders, cancelOrder, cancelGridOrders, closeAllPositions,
        manualEntry, manualAdd, manualReduce,
        commands
    } = useBotStore();

    const connection = useConnectionStore(state => state.connections.find(c => c.id === connectionId));
    const account = connection && accountData.get(connection);
    const globalPositions = account?.positions ?? EMPTY_POSITIONS;
    const globalGridOrders = account?.gridOrders ?? EMPTY_GRID_ORDERS;
    const selectedHere = detailSelection === selectionKey;
    const selectedBotDetail = selectedHere ? loadedDetail : null;
    const selectedBotCandles = selectedHere ? loadedCandles : EMPTY_CANDLES;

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
        owner?: typeof connection;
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
    useEffect(() => () => {
        referenceRequestId.current++;
        refTradeCache.current = { key: '', trades: {} };
    }, [connection, selectionKey]);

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
    const readSelectedTrades = useCallback((owner: NonNullable<typeof connection>, signal: AbortSignal) => {
        const candles = selectedBotCandlesRef.current;
        // The existing window bounds both the initial read and later refreshes.
        return getTrades(owner, pair!, TRADES_PERIOD_LIMIT, selectedConfig, signal,
            candles[0].time, candles[candles.length - 1].time + 1);
    }, [pair, selectedConfig]);
    const {
        value: selectedPairTrades = EMPTY_TRADES, status: pairTradesQuery,
        refresh: refreshPairTrades, update: updatePairTrades,
    } = useScopedQuery(connection, readSelectedTrades, selectionKey);
    const fetchSelectedTrades = useCallback(async () => {
        if (pair && selectedBotCandlesRef.current.length) await refreshPairTrades();
    }, [pair, refreshPairTrades]);

    // The screen loads in two waves. A browser opens at most six connections
    // to one bot, and opening this screen used to ask for ten things at once:
    // the positions on the chart waited behind a balance and an entry-block
    // list (0.3s asked alone, 1.2s on the screen), all of it sharing the line
    // the candles were coming down. The first wave is what the chart and the
    // position on it are drawn from; the rest waits until both have answered.
    // Kept per connection, so switching pairs within one bot does not restart
    // its pollers. A wave a later selection has replaced does not report.
    const [chartLoaded, setChartLoaded] = useState<{ connection: typeof connection; pair: string; config?: string } | null>(null);
    const [positionsLoaded, setPositionsLoaded] = useState<typeof connection>(undefined);

    useEffect(() => {
        if (!connectionId || !pair) return;
        let current = true;
        const timer = setTimeout(() => {
            void selectBot(connectionId, pair, selectedConfig).finally(() => {
                if (current) setChartLoaded({ connection, pair, config: selectedConfig });
            });
        }, 0);
        return () => { current = false; clearTimeout(timer); cancelInflight(); };
    }, [connection, connectionId, pair, selectedConfig, selectBot, cancelInflight]);

    useEffect(() => {
        if (!connection) return;
        let current = true;
        const timer = setTimeout(() => {
            void fetchGlobalData(connection.id).finally(() => {
                if (current) setPositionsLoaded(connection);
            });
        }, 0);
        return () => { current = false; clearTimeout(timer); };
    }, [connection, fetchGlobalData]);

    useEffect(() => {
        if (connection && activeTab === 'history') {
            fetchGlobalTrades(connection.id, tradesLimit);
        }
    }, [connection, activeTab, tradesLimit, fetchGlobalTrades]);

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
    const secondWave = !!connection && chartLoaded?.connection === connection && positionsLoaded === connection;
    const secondWaveForPair = secondWave && chartLoaded?.pair === pair;
    const chartLoadedHere = chartLoaded?.connection === connection && chartLoaded?.pair === pair
        && chartLoaded?.config === selectedConfig;
    // When this pair's window has had the rest of its opening bars laid in front.
    const [filled, setFilled] = useState<{ connection: typeof connection; pair: string } | null>(null);
    const filledHere = filled?.connection === connection && filled?.pair === pair;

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
        return () => clearTimeout(timer);
    }, [connection, pair, selectedPairPositionCount, hasBotCandles, fetchSelectedTrades]);

    // Slow polling: detail + candles + positions/grid (5s, completion-based)
    const pollDetail = useCallback(async () => {
        if (!connectionId || !pair) return;
        const tasks = [
            refreshBot(connectionId, pair, selectedConfig),
            fetchGlobalData(connectionId),
        ];
        if (pairTradesQuery?.error || activeTab === 'history') tasks.push(fetchSelectedTrades());
        if (activeTab === 'history') tasks.push(fetchGlobalTrades(connectionId, tradesLimit));
        await Promise.all(tasks);
    }, [connectionId, pair, selectedConfig, refreshBot, fetchGlobalData, activeTab, pairTradesQuery?.error, fetchSelectedTrades, fetchGlobalTrades, tradesLimit]);
    usePolling(pollDetail, 5000, !!connectionId && !!pair);


    // Hooks must be called before any early return
    const currentPair = selectedBotDetail?.status.pair;
    const configName = selectedBotDetail?.status.config_name;
    const operatorTrades = useMemo(() => selectedPairTrades.filter(t => t.entry_origin === 'operator'), [selectedPairTrades]);
    const chartTrades = useMemo(
        () => tradeOrigin === 'signal' ? selectedPairTrades.filter(t => t.entry_origin !== 'operator') : selectedPairTrades,
        [selectedPairTrades, tradeOrigin],
    );
    const visibleGlobalTrades = account?.trades ?? EMPTY_TRADES;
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

    const { value: accountBalance, status: balanceQuery, refresh: fetchBalance } = useScopedQuery(connection, getBalance);
    const { value: allRiskStatuses, status: riskQuery, refresh: fetchRiskStatuses, update: updateRiskStatuses } = useScopedQuery(connection, getRiskStatus);
    const { value: entryBlocks = EMPTY_BLOCKS, status: blocksQuery, refresh: fetchEntryBlocks } = useScopedQuery(connection, getEntryBlocks);
    const streamStatuses = useMemo(() => connectionId ? allStreamStatuses[connectionId] ?? [] : [], [allStreamStatuses, connectionId]);
    const [expandedStream, setExpandedStream] = useState<string | null>(null);
    usePolling(fetchBalance, 10_000, secondWave, true);
    usePolling(fetchRiskStatuses, RISK_STATUS_POLL_MS, secondWave, true);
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
        () => allRiskStatuses?.find(rs => rs.strategy_id === configName) ?? null,
        [allRiskStatuses, configName],
    );

    const referenceKey = `${selectionKey}:${riskStatus?.ref_generated_at ?? ''}:${riskStatus?.availability?.reference ?? ''}`;
    const referenceAvailable = riskStatus?.availability?.reference === 'available';
    const referenceMode = referenceAvailable && referenceState.owner === connection && referenceState.key === referenceKey ? referenceState.mode : 'none';
    const referenceTrades = referenceAvailable && referenceState.owner === connection && referenceState.key === referenceKey ? referenceState.trades : [];

    // Scope cached overlays to the accepted artifact, including its generation time.
    const handleReferenceModeChange = useCallback(async (mode: ReferenceMode) => {
        const requestId = ++referenceRequestId.current;
        if (mode === 'none') {
            setReferenceState({ owner: connection, key: referenceKey, mode, trades: [] });
            return;
        }
        const step = 'step1';
        if (refTradeCache.current.key !== referenceKey) {
            refTradeCache.current = { key: referenceKey, trades: {} };
        }
        const cached = refTradeCache.current.trades[step];
        if (cached) {
            setReferenceState({ owner: connection, key: referenceKey, mode, trades: cached });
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
            updateRiskStatuses(previous => previous.map(status => status.strategy_id === configName ? rs : status));
            const key = `${selectionKey}:${rs.ref_generated_at ?? ''}:${rs.availability?.reference ?? ''}`;
            if (rs.availability?.reference !== 'available') {
                setReferenceState({ owner: connection, key, mode: 'none', trades: [] });
                return;
            }
            const trades = rs.vanilla_trades ?? [];
            refTradeCache.current = { key, trades: { ...(refTradeCache.current.key === key ? refTradeCache.current.trades : {}), [step]: trades } };
            setReferenceState({ owner: connection, key, mode, trades });
        } catch { /* non-critical: leave referenceTrades empty */ }
    }, [connection, configName, pair, selectionKey, referenceKey, selectedBotCandles, updateRiskStatuses]);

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
    useEffect(() => () => { olderAbortRef.current?.abort(); }, [connection, connectionId, pair, selectedConfig]);

    const fetchOlderSelectedTrades = useCallback(async (start: number, end: number, signal: AbortSignal) => {
        if (!connection || !pair) return;
        try {
            const older = await getTrades(connection, pair, TRADES_PERIOD_LIMIT, selectedConfig, signal, start, end);
            if (signal.aborted) return;
            updatePairTrades(current => {
                const known = new Set(current.map(t => t.trade_id));
                const additions = older.filter(t => !known.has(t.trade_id));
                return additions.length === 0 ? current : [...additions, ...current];
            });
        } catch (err) {
            const code = getErrorCode(err);
            if (!signal.aborted && code !== 'ERR_CANCELED') console.error('Failed to fetch older trades', err);
        }
    }, [connection, pair, selectedConfig, updatePairTrades]);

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
        void filling.finally(() => setFilled({ connection, pair }));
    }, [connection, connectionId, pair, chartLoadedHere, selectionKey, selectedBotCandles.length, loadOlderHistory]);

    const starting = isPending(commands, commandKey.start);
    const stopping = isPending(commands, commandKey.stop);
    const cancellingPairOrders = isPending(commands, commandKey.cancelPairOrders(pair ?? '', configName));

    // Use WS price with fallback to detail's price from REST. Kept available
    // even while the body is loading, since the GLOBAL VIEW tab panel below
    // (which stays on screen during a switch) uses it too.
    const livePrice = wsPrice ?? selectedBotDetail?.status.current_price ?? null;
    const candlePrecision = useMemo(() => pricePrecisionOf(selectedBotCandles), [selectedBotCandles]);
    const detailStatus = selectedHere ? detailQuery : undefined;
    const candlesStatus = selectedHere ? candleQuery : undefined;
    const isLoading = !selectedHere || !!detailStatus?.pending;
    const leverageHere = selectedGlobalPosition?.leverage
        ?? (bindingInDetail
            ? selectedBotDetail?.leverage_binding?.leverage ?? null
            : connection && strategyLeverage.key === `${connection.id}:${pair}` ? strategyLeverage.leverage : null);

    return <BotDetailView
        venue={venue}
        selectedBotDetail={selectedBotDetail}
        connectionId={connectionId}
        startBot={startBot}
        starting={starting}
        stopBot={stopBot}
        stopping={stopping}
        commands={commands}
        streamStatuses={streamStatuses}
        expandedStream={expandedStream}
        setExpandedStream={setExpandedStream}
        isDisconnected={isDisconnected}
        connStatus={connStatus}
        connectionBots={connectionBots}
        sensors={sensors}
        handleDragEnd={handleDragEnd}
        pair={pair}
        selectedConfig={selectedConfig}
        globalPositions={globalPositions}
        entryBlocks={entryBlocks}
        navigate={navigate}
        cancelPairOrders={cancelPairOrders}
        configName={configName}
        cancellingPairOrders={cancellingPairOrders}
        cancelOrder={cancelOrder}
        detailStatus={detailStatus}
        candlesStatus={candlesStatus}
        hasBotCandles={hasBotCandles}
        pairTradesQuery={pairTradesQuery}
        balanceQuery={balanceQuery}
        riskQuery={riskQuery}
        blocksQuery={blocksQuery}
        liftBlock={liftBlock}
        blockCommand={blockCommand}
        riskStatus={riskStatus}
        operatorTrades={operatorTrades}
        tradeOrigin={tradeOrigin}
        setTradeOrigin={setTradeOrigin}
        referenceMode={referenceMode}
        referenceTrades={referenceTrades}
        selectedBotCandles={selectedBotCandles}
        referenceAvailable={referenceAvailable}
        handleReferenceModeChange={handleReferenceModeChange}
        diffOnly={diffOnly}
        setDiffOnly={setDiffOnly}
        livePrice={livePrice}
        isLoading={isLoading}
        liveKline={liveKline}
        chartTrades={chartTrades}
        chartGridOrders={chartGridOrders}
        candlePrecision={candlePrecision}
        setChartPopover={setChartPopover}
        handleNearHistoryStart={handleNearHistoryStart}
        historyLeadBars={HISTORY_PAGE_BARS}
        activeTab={activeTab}
        setActiveTab={setActiveTab}
        account={account}
        selectedGlobalPosition={selectedGlobalPosition}
        leverageHere={leverageHere}
        manualEntry={manualEntry}
        manualAdd={manualAdd}
        manualReduce={manualReduce}
        closePosition={closePosition}
        setBlockCommand={setBlockCommand}
        setBlockModal={setBlockModal}
        closeAllPositions={closeAllPositions}
        accountBalance={accountBalance}
        globalGridOrders={globalGridOrders}
        cancelGridOrders={cancelGridOrders}
        visibleGlobalTrades={visibleGlobalTrades}
        tradesLimit={tradesLimit}
        setTradesLimit={setTradesLimit}
        blockModal={blockModal}
        saveBlock={saveBlock}
        selectedTrade={selectedTrade}
        setSelectedTrade={setSelectedTrade}
        chartPopover={chartPopover}
    />;
};
