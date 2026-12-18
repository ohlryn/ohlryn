import { create } from 'zustand';
import type { BotStatus, BotDetail, Candle, StreamStatus, AccountBalance, ManualSummary, EntryBlock, Position, GridOrder } from '../types';
import { getBots, getBotDetail, controlBot, controlTrader, getCandles, getCandlesPeriod, FIRST_PAINT_CANDLE_LIMIT, INITIAL_CANDLE_LIMIT, getAllPositions, getAllTrades, getAllGridOrders, cancelOrder as apiCancelOrder, cancelAllOrders as apiCancelAllOrders, cancelGridOrders as apiCancelGridOrders, closeAllPositions as apiCloseAllPositions, manualEntry as apiManualEntry, manualAdd as apiManualAdd, manualReduce as apiManualReduce } from '../services/api';
import { useConnectionStore, type BotConnection } from './connectionStore';
import { normalizeStreamStatuses } from '../utils/streamStatus';
import { getApiErrorDetail, getErrorCode, getErrorMessage, getHttpStatus, isAbortError } from '../utils/errors';
import { startVisiblePolling } from '../utils/pageVisibility';
import { commandKey, type CommandStates } from '../utils/commands';
import { mergeCandles, prependCandles } from '../utils/candles';

export interface BotStatusWithConnection extends BotStatus {
    connectionId: string;
    connectionName: string;
}

export interface ConnectionStatus {
    status: 'connected' | 'error';
    error?: string;
    lastSeen?: number;
    uptimeSeconds?: number;
}

export interface AccountSummary {
    account_balance: AccountBalance | null;
    open_position_count: number | null;
    /** The operator's own holdings on this account, apart from every strategy. */
    manual?: ManualSummary | null;
    /** Entry blocks in force or scheduled on this bot. */
    entry_blocks?: EntryBlock[];
}

interface AccountData {
    positions?: Position[];
    gridOrders?: GridOrder[];
}

interface BotState {
    bots: BotStatusWithConnection[];
    connectionStatuses: Record<string, ConnectionStatus>;
    streamStatuses: Record<string, StreamStatus[]>;
    accountSummaries: Record<string, AccountSummary>;
    selectedBotDetail: BotDetail | null;
    selectedBotConnectionId: string | null;
    selectedBotCandles: Candle[];
    isLoading: boolean;
    error: string | null;
    /** In-progress and failed operator commands, by `commandKey`. */
    commands: CommandStates;

    /** `fresh`: a read after a command must not join a request that started before it. */
    fetchBots: (options?: { fresh?: boolean }) => Promise<void>;
    startPolling: () => void;
    stopPolling: () => void;
    selectBot: (connectionId: string, pair: string, configName?: string) => Promise<void>;
    refreshBot: (connectionId: string, pair: string, configName?: string) => Promise<void>;
    /**
     * One scroll-back page of candles for the current selection: `[start, end)`,
     * laid in front of what is already held. Resolves to whether any bar was
     * actually added -- false for an empty answer or one a stale/aborted or
     * since-switched-away request must not apply.
     */
    fetchOlderCandles: (
        connectionId: string, pair: string, configName: string | undefined,
        start: number, end: number, signal: AbortSignal,
    ) => Promise<boolean>;
    cancelInflight: () => void;
    startBot: (connectionId: string) => Promise<void>;
    stopBot: (connectionId: string) => Promise<void>;
    /** Resolves to whether the close went through; a failure is in `commands`. */
    closePosition: (connectionId: string, pair: string, strategyId?: string) => Promise<boolean>;
    cancelAllOrders: (connectionId: string) => Promise<void>;
    cancelPairOrders: (connectionId: string, pair: string, strategyId?: string) => Promise<void>;
    cancelOrder: (connectionId: string, pair: string, ids: { client_order_id?: string; order_id?: string }) => Promise<void>;
    cancelGridOrders: (connectionId: string) => Promise<void>;
    closeAllPositions: (connectionId: string) => Promise<void>;
    /** The manual orders resolve to whether they went through; a failure is in `commands`. */
    manualEntry: (connectionId: string, pair: string, side: 'long' | 'short', stakeAmount?: number, leverage?: number) => Promise<boolean>;
    manualAdd: (connectionId: string, pair: string, stakeAmount: number) => Promise<boolean>;
    manualReduce: (connectionId: string, pair: string, amount: number) => Promise<boolean>;
    clearError: () => void;

    accountData: ReadonlyMap<BotConnection, AccountData>;
    globalTrades: import('../types').TradeHistory[];
    globalTradesConnectionId: string | null;
    fetchGlobalData: (connectionId: string, options?: { fresh?: boolean }) => Promise<void>;
    fetchGlobalTrades: (connectionId: string, limit?: number) => Promise<void>;
}

// Module-level state for Dashboard polling
let stopPollingLoop: (() => void) | null = null;
const BASE_POLL_INTERVAL = 5000;
const MAX_POLL_INTERVAL = 60000;
let currentPollInterval = BASE_POLL_INTERVAL;

// Module-level state for request lifecycle (not reactive UI state)
let selectAbortController: AbortController | null = null;
let refreshAbortController: AbortController | null = null;
const latestAccountRead = new WeakMap<BotConnection, symbol>();
let globalTradesRequestId = 0;
// One detail refresh runs at a time. A request that arrives meanwhile is not
// dropped -- it was made because something changed -- but waits and runs once
// after the current one, together with every other request that arrived.
type RefreshTarget = { connectionId: string; pair: string; configName?: string };
let activeRefresh: Promise<void> | null = null;
type QueuedRefresh = { target: RefreshTarget; promise: Promise<void> };
let queuedRefresh: QueuedRefresh | null = null;
// The selection the store's detail belongs to.
let selectedKey: string | null = null;
// Candles of selections the screen has left, so coming back asks only for the
// bars since instead of the window again. A bounded few, and only while recent:
// an incremental read from an old bar would leave a gap if the run no longer
// retains the bars in between.
const CANDLE_CACHE_SIZE = 4;
const CANDLE_CACHE_MAX_AGE_MS = 10 * 60 * 1000;
const candleCache = new Map<string, { candles: Candle[]; at: number }>();
const COMMAND_FAILURE_MS = 10_000;

function formatError(err: unknown): string {
    if (getHttpStatus(err) === 401) return 'Authentication failed';
    const code = getErrorCode(err);
    if (code === 'ECONNREFUSED' || code === 'ERR_NETWORK') return 'Connection refused';
    if (code === 'ETIMEDOUT') return 'Connection timed out';
    return getErrorMessage(err, 'Unknown error');
}

function pick<T>(record: Record<string, T>, ids: Set<string>): Record<string, T> {
    return Object.fromEntries(Object.entries(record).filter(([id]) => ids.has(id)));
}

/** The record with `id` set to `value`, or without `id` when there is none. */
function without<T>(record: Record<string, T>, id: string, value?: T): Record<string, T> {
    const rest = Object.fromEntries(Object.entries(record).filter(([key]) => key !== id));
    return value === undefined ? rest : { ...rest, [id]: value };
}

const selectionKey = (connectionId: string, pair: string, configName?: string) =>
    `${connectionId}\u0000${pair}\u0000${configName ?? ''}`;

function isCurrentBotSelection(current: BotDetail | null, pair: string, configName?: string): boolean {
    if (!current) return true;
    if (current.status.pair !== pair) return false;
    if (configName && current.status.config_name !== configName) return false;
    return true;
}

export const useBotStore = create<BotState>((set, get) => ({
    bots: [],
    connectionStatuses: {},
    streamStatuses: {},
    accountSummaries: {},
    selectedBotDetail: null,
    selectedBotConnectionId: null,
    selectedBotCandles: [],
    isLoading: false,
    error: null,

    startPolling: () => {
        if (stopPollingLoop) return;
        currentPollInterval = BASE_POLL_INTERVAL;
        // The first StrictMode mount is torn down synchronously; the immediate
        // poll is scheduled so stopPolling can cancel it before it reaches the
        // server. A hidden tab is not polled.
        stopPollingLoop = startVisiblePolling(
            () => get().fetchBots(),
            () => currentPollInterval,
            true,
        );
    },

    stopPolling: () => {
        stopPollingLoop?.();
        stopPollingLoop = null;
    },

    fetchBots: async ({ fresh = false } = {}) => {
        const connections = useConnectionStore.getState().connections;
        let hasError = false;

        // Each connection is shown as soon as it answers. Waiting for all of
        // them held every card back for as long as the slowest bot took, and a
        // bot whose loop is busy can take seconds. Until its answer arrives a
        // connection keeps what it showed last.
        const settle = (id: string, bots: BotStatusWithConnection[], status: ConnectionStatus, streams?: StreamStatus[], summary?: AccountSummary) => {
            const live = new Set(useConnectionStore.getState().connections.map(c => c.id));
            set(state => ({
                bots: [...state.bots.filter(b => b.connectionId !== id && live.has(b.connectionId)), ...(live.has(id) ? bots : [])],
                connectionStatuses: pick({ ...state.connectionStatuses, [id]: status }, live),
                streamStatuses: pick(without(state.streamStatuses, id, streams), live),
                accountSummaries: pick(without(state.accountSummaries, id, summary), live),
            }));
        };

        await Promise.all(connections.map(async (conn) => {
            try {
                const data = await getBots(conn, undefined, { fresh });
                settle(
                    conn.id,
                    data.bots.map(bot => ({ ...bot, connectionId: conn.id, connectionName: conn.name })),
                    { status: 'connected', lastSeen: Date.now(), uptimeSeconds: data.uptime_seconds },
                    normalizeStreamStatuses(data.streams),
                    {
                        account_balance: data.account_balance ?? null,
                        open_position_count: data.open_position_count === undefined ? 0 : data.open_position_count,
                        manual: data.manual ?? null,
                        entry_blocks: data.entry_blocks ?? [],
                    },
                );
            } catch (err) {
                hasError = true;
                settle(conn.id, [], { status: 'error', error: formatError(err) });
            }
        }));
        // A connection removed with nothing in flight has no answer to clear it.
        const live = new Set(useConnectionStore.getState().connections.map(c => c.id));
        set(state => ({
            bots: state.bots.filter(b => live.has(b.connectionId)),
            connectionStatuses: pick(state.connectionStatuses, live),
            streamStatuses: pick(state.streamStatuses, live),
            accountSummaries: pick(state.accountSummaries, live),
        }));

        // Exponential backoff: double interval on error, reset on all-success
        if (hasError) {
            currentPollInterval = Math.min(currentPollInterval * 2, MAX_POLL_INTERVAL);
        } else {
            currentPollInterval = BASE_POLL_INTERVAL;
        }
    },

    selectBot: async (connectionId: string, pair: string, configName?: string) => {
        // What the store already shows for this selection stays on screen and is
        // updated behind it. Only a different selection starts from nothing.
        const key = selectionKey(connectionId, pair, configName);
        if (get().selectedBotDetail && selectedKey === key) {
            await get().refreshBot(connectionId, pair, configName);
            return;
        }
        const leaving = selectedKey;
        if (leaving && leaving !== key && get().selectedBotCandles.length > 0) {
            candleCache.delete(leaving);
            candleCache.set(leaving, { candles: get().selectedBotCandles, at: Date.now() });
            while (candleCache.size > CANDLE_CACHE_SIZE) candleCache.delete(candleCache.keys().next().value as string);
        }
        const cached = candleCache.get(key);
        const remembered = cached && Date.now() - cached.at < CANDLE_CACHE_MAX_AGE_MS ? cached.candles : [];
        candleCache.delete(key);
        selectedKey = key;
        selectAbortController?.abort();
        refreshAbortController?.abort();
        queuedRefresh = null;

        set({ selectedBotDetail: null, selectedBotConnectionId: connectionId, selectedBotCandles: remembered, isLoading: true, error: null });

        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) {
            set({ error: 'Connection not found', isLoading: false });
            return;
        }

        const controller = new AbortController();
        selectAbortController = controller;

        try {
            await Promise.all([
                getBotDetail(conn, pair, controller.signal, configName).then(detail => {
                    if (controller.signal.aborted) return;
                    set({
                        selectedBotDetail: detail,
                        isLoading: false,
                        error: null,
                        connectionStatuses: {
                            ...get().connectionStatuses,
                            [connectionId]: { status: 'connected', lastSeen: Date.now() },
                        },
                    });
                }),
                getCandles(conn, pair, FIRST_PAINT_CANDLE_LIMIT, remembered.at(-1)?.time ?? 0, controller.signal, configName).then(candles => {
                    // Merged against current state, not the `remembered` snapshot:
                    // the same staleness this selection's own detail/candle load
                    // cannot yet race (nothing is interactive before it resolves),
                    // but keeping the same shape as `loadRefresh` avoids the bug
                    // reappearing if this ever starts racing another writer.
                    if (!controller.signal.aborted) set(state => ({ selectedBotCandles: mergeCandles(state.selectedBotCandles, candles) }));
                }),
            ]);
        } catch (err) {
            if (isAbortError(err)) {
                // A newer selection took the loading flag over. Otherwise the load
                // was cancelled and nothing else will put the flag down.
                if (selectAbortController === controller) set({ isLoading: false });
                return;
            }
            controller.abort();
            set({
                error: formatError(err),
                isLoading: false,
                connectionStatuses: {
                    ...get().connectionStatuses,
                    [connectionId]: { status: 'error', error: formatError(err) },
                },
            });
        } finally {
            if (selectAbortController === controller) selectAbortController = null;
        }
    },

    refreshBot: (connectionId: string, pair: string, configName?: string) => {
        if (selectAbortController && !selectAbortController.signal.aborted) return Promise.resolve();
        const target = { connectionId, pair, configName };
        if (!activeRefresh) return runRefresh(target);
        if (queuedRefresh) {
            queuedRefresh.target = target;
            return queuedRefresh.promise;
        }
        const queued: QueuedRefresh = { target, promise: Promise.resolve() };
        queued.promise = activeRefresh.then(() => {
            if (queuedRefresh !== queued) return; // cancelled while it waited
            queuedRefresh = null;
            return runRefresh(queued.target);
        });
        queuedRefresh = queued;
        return queued.promise;
    },

    fetchOlderCandles: async (connectionId, pair, configName, start, end, signal) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return false;
        const key = selectionKey(connectionId, pair, configName);
        try {
            const { candles } = await getCandlesPeriod(conn, pair, start, end, configName, signal);
            if (signal.aborted || key !== selectedKey || candles.length === 0) return false;
            let added = false;
            set(state => {
                const merged = prependCandles(state.selectedBotCandles, candles);
                added = merged !== state.selectedBotCandles;
                return added ? { selectedBotCandles: merged } : {};
            });
            return added;
        } catch (err) {
            if (isAbortError(err)) return false;
            // A real failure (timeout, 5xx) is not the same answer as "this
            // period has no bars": a caller counting empties toward "no more
            // history" must not count this with them, or a transient failure
            // permanently stops the scroll where a retry would have worked.
            throw err;
        }
    },

    cancelInflight: () => {
        selectAbortController?.abort();
        refreshAbortController?.abort();
        queuedRefresh = null;
    },

    commands: {},

    startBot: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.start, async () => {
            await controlTrader(conn, 'start');
            await get().fetchBots({ fresh: true });
            await refreshSelected(connectionId);
        });
    },

    stopBot: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.stop, async () => {
            await controlTrader(conn, 'stop');
            await get().fetchBots({ fresh: true });
            await refreshSelected(connectionId);
        });
    },

    closePosition: async (connectionId: string, pair: string, strategyId?: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return false;
        // The strategy is the position's owner, not the screen's: the screen stays
        // on what it shows and is refreshed in place.
        return runCommand(commandKey.closePosition(pair, strategyId), async () => {
            await controlBot(conn, pair, 'close_position', strategyId);
            await refreshScreen(connectionId);
        });
    },

    cancelAllOrders: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.cancelAllOrders, async () => {
            await apiCancelAllOrders(conn);
            await refreshScreen(connectionId);
        });
    },

    cancelPairOrders: async (connectionId: string, pair: string, strategyId?: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.cancelPairOrders(pair, strategyId), async () => {
            const configName = strategyId ?? (get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined);
            await controlBot(conn, pair, 'cancel_all_orders', configName);
            await refreshScreen(connectionId);
        });
    },

    cancelOrder: async (connectionId: string, pair: string, ids: { client_order_id?: string; order_id?: string }) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.cancelOrder(pair, ids.client_order_id ?? ids.order_id ?? ''), async () => {
            await apiCancelOrder(conn, pair, ids);
            await refreshScreen(connectionId);
        });
    },

    cancelGridOrders: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.cancelGridOrders, async () => {
            await apiCancelGridOrders(conn);
            await refreshScreen(connectionId);
        });
    },

    closeAllPositions: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        await runCommand(commandKey.closeAll, async () => {
            await apiCloseAllPositions(conn);
            await refreshScreen(connectionId);
        });
    },

    manualEntry: async (connectionId, pair, side, stakeAmount, leverage) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return false;
        return runCommand(commandKey.manual, async () => {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualEntry(conn, pair, {
                side,
                stake_amount: stakeAmount ?? null,
                leverage: leverage ?? null,
            }, configName);
            await refreshScreen(connectionId);
        });
    },

    manualAdd: async (connectionId, pair, stakeAmount) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return false;
        return runCommand(commandKey.manual, async () => {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualAdd(conn, pair, { stake_amount: stakeAmount }, configName);
            await refreshScreen(connectionId);
        });
    },

    manualReduce: async (connectionId, pair, amount) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return false;
        return runCommand(commandKey.manual, async () => {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualReduce(conn, pair, { amount }, configName);
            await refreshScreen(connectionId);
        });
    },

    clearError: () => set({ error: null }),

    accountData: new Map(),
    globalTrades: [],
    globalTradesConnectionId: null,

    fetchGlobalData: async (connectionId: string, { fresh = false } = {}) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        const request = Symbol();
        latestAccountRead.set(conn, request);

        const publish = async <K extends keyof AccountData>(key: K, read: () => Promise<AccountData[K]>) => {
            try {
                const value = await read();
                if (latestAccountRead.get(conn) !== request) return;
                set(state => ({
                    accountData: new Map(state.accountData).set(conn, { ...state.accountData.get(conn), [key]: value }),
                }));
            } catch (err) {
                if (!isAbortError(err)) console.error('Failed to fetch account data', err);
            }
        };

        await Promise.all([
            publish('positions', () => getAllPositions(conn, undefined, { fresh })),
            publish('gridOrders', () => getAllGridOrders(conn, undefined, { fresh })),
        ]);
    },

    fetchGlobalTrades: async (connectionId: string, limit: number = 100) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        const requestId = ++globalTradesRequestId;
        try {
            const trades = await getAllTrades(conn, limit);
            if (requestId === globalTradesRequestId) {
                set({ globalTrades: trades, globalTradesConnectionId: connectionId });
            }
        } catch (err) {
            if (isAbortError(err)) return;
            console.error("Failed to fetch global trades", err);
        }
    }
}));

// Editing or removing a connection discards its account snapshot and any pending writes.
useConnectionStore.subscribe(({ connections }, previous) => {
    if (connections === previous.connections) return;
    const live = new Set(connections);
    const current = useBotStore.getState().accountData;
    const accountData = new Map(current);
    for (const conn of previous.connections) {
        if (live.has(conn)) continue;
        latestAccountRead.delete(conn);
        accountData.delete(conn);
    }
    if (accountData.size !== current.size) useBotStore.setState({ accountData });
});

// --- Detail refresh and operator commands -----------------------------------
// These sit below the store because they read and write it by name; they only
// run once an action calls them, when `useBotStore` exists.

async function loadRefresh({ connectionId, pair, configName }: RefreshTarget): Promise<void> {
    const { getState: get, setState: set } = useBotStore;
    const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
    if (!conn || get().selectedBotConnectionId !== connectionId) return;

    refreshAbortController?.abort();
    const controller = new AbortController();
    refreshAbortController = controller;

    try {
        const existing = get().selectedBotCandles;
        const lastTime = existing.length > 0 ? existing[existing.length - 1].time : 0;

        const [detail, newCandles] = await Promise.all([
            getBotDetail(conn, pair, controller.signal, configName),
            getCandles(conn, pair, INITIAL_CANDLE_LIMIT, lastTime, controller.signal, configName),
        ]);

        if (controller.signal.aborted) return;
        const current = get().selectedBotDetail;
        if (!isCurrentBotSelection(current, pair, configName)) return;

        set(state => ({
            selectedBotDetail: detail,
            // Merged against the *current* candles, not the snapshot taken
            // before this request started: a scroll-back page can have
            // prepended older bars while this was in flight, and merging
            // against the stale snapshot would silently drop them.
            selectedBotCandles: mergeCandles(state.selectedBotCandles, newCandles),
            error: null,
            connectionStatuses: {
                ...state.connectionStatuses,
                [connectionId]: { status: 'connected', lastSeen: Date.now() },
            },
        }));
    } catch (err) {
        if (isAbortError(err)) return;
        set({
            error: formatError(err),
            connectionStatuses: {
                ...get().connectionStatuses,
                [connectionId]: { status: 'error', error: formatError(err) },
            },
        });
    }
}

function runRefresh(target: RefreshTarget): Promise<void> {
    const run: Promise<void> = loadRefresh(target).finally(() => {
        if (activeRefresh === run) activeRefresh = null;
    });
    activeRefresh = run;
    return run;
}

/** Refreshes the visible strategy when its connection is still the one the command acted on. */
function refreshSelected(connectionId: string): Promise<void> {
    const { selectedBotDetail: selected, selectedBotConnectionId } = useBotStore.getState();
    return selected && selectedBotConnectionId === connectionId
        ? useBotStore.getState().refreshBot(connectionId, selected.status.pair, selected.status.config_name)
        : Promise.resolve();
}

/** After a command: the screen's detail and the account-wide lists, read after the command. */
async function refreshScreen(connectionId: string): Promise<void> {
    await Promise.all([
        refreshSelected(connectionId),
        useBotStore.getState().fetchGlobalData(connectionId, { fresh: true }),
    ]);
}

function setCommand(key: string, state: CommandStates[string] | undefined) {
    useBotStore.setState(current => {
        const { [key]: _dropped, ...rest } = current.commands;
        void _dropped;
        return { commands: state ? { ...rest, [key]: state } : rest };
    });
}

/** The reason a command failed, as the server gave it when it did. */
function commandFailure(err: unknown): string {
    const status = getHttpStatus(err);
    return status !== undefined && status !== 401 ? getApiErrorDetail(err, formatError(err)) : formatError(err);
}

/**
 * Runs `work` as the command `key`. The command stays in progress until `work`
 * ends, including the refresh that shows its effect, so the button cannot be
 * pressed again against a screen that still shows the old state. A command
 * already in progress is not started twice. Resolves to whether it succeeded.
 */
async function runCommand(key: string, work: () => Promise<void>): Promise<boolean> {
    if (useBotStore.getState().commands[key]?.status === 'pending') return false;
    setCommand(key, { status: 'pending' });
    try {
        await work();
        setCommand(key, undefined);
        return true;
    } catch (err) {
        const failed = { status: 'failed', message: commandFailure(err) } as const;
        setCommand(key, failed);
        // A failure is about that attempt. It must not greet a later, unrelated
        // row that happens to reuse the key.
        setTimeout(() => {
            if (useBotStore.getState().commands[key] === failed) setCommand(key, undefined);
        }, COMMAND_FAILURE_MS);
        return false;
    }
}
