import { create } from 'zustand';
import type { BotStatus, BotDetail, Candle, StreamStatus, AccountBalance } from '../types';
import { getBots, getBotDetail, controlBot, controlTrader, getCandles, getAllPositions, getAllTrades, getAllGridOrders, cancelOrder as apiCancelOrder, cancelAllOrders as apiCancelAllOrders, cancelGridOrders as apiCancelGridOrders, closeAllPositions as apiCloseAllPositions, manualEntry as apiManualEntry, manualAdd as apiManualAdd, manualReduce as apiManualReduce } from '../services/api';
import { useConnectionStore } from './connectionStore';
import { normalizeStreamStatuses } from '../utils/streamStatus';
import { getErrorCode, getErrorMessage, getHttpStatus, isAbortError } from '../utils/errors';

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
}

interface BotState {
    bots: BotStatusWithConnection[];
    connectionStatuses: Record<string, ConnectionStatus>;
    streamStatuses: Record<string, StreamStatus[]>;
    accountSummaries: Record<string, AccountSummary>;
    selectedBotDetail: BotDetail | null;
    selectedBotCandles: Candle[];
    isLoading: boolean;
    error: string | null;

    fetchBots: () => Promise<void>;
    startPolling: () => void;
    stopPolling: () => void;
    selectBot: (connectionId: string, pair: string, configName?: string) => Promise<void>;
    refreshBot: (connectionId: string, pair: string, configName?: string) => Promise<void>;
    cancelInflight: () => void;
    startBot: (connectionId: string) => Promise<void>;
    stopBot: (connectionId: string) => Promise<void>;
    closePosition: (connectionId: string, pair: string, strategyId?: string) => Promise<void>;
    cancelAllOrders: (connectionId: string) => Promise<void>;
    cancelPairOrders: (connectionId: string, pair: string, strategyId?: string) => Promise<void>;
    cancelOrder: (connectionId: string, pair: string, ids: { client_order_id?: string; order_id?: string }) => Promise<void>;
    cancelGridOrders: (connectionId: string) => Promise<void>;
    closeAllPositions: (connectionId: string) => Promise<void>;
    manualEntry: (connectionId: string, pair: string, side: 'long' | 'short', stakeAmount?: number, leverage?: number) => Promise<void>;
    manualAdd: (connectionId: string, pair: string, stakeAmount: number) => Promise<void>;
    manualReduce: (connectionId: string, pair: string, amount: number) => Promise<void>;
    clearError: () => void;

    globalPositions: import('../types').Position[];
    globalTrades: import('../types').TradeHistory[];
    globalTradesConnectionId: string | null;
    globalGridOrders: import('../types').GridOrder[];
    fetchGlobalData: (connectionId: string) => Promise<void>;
    fetchGlobalTrades: (connectionId: string, limit?: number) => Promise<void>;
}

// Module-level state for Dashboard polling
let pollTimeoutId: ReturnType<typeof setTimeout> | null = null;
let pollingStopped = true;
let pollingGeneration = 0;
const BASE_POLL_INTERVAL = 5000;
const MAX_POLL_INTERVAL = 60000;
let currentPollInterval = BASE_POLL_INTERVAL;

// Module-level state for request lifecycle (not reactive UI state)
let selectAbortController: AbortController | null = null;
let refreshAbortController: AbortController | null = null;
let globalTradesRequestId = 0;
let isRefreshing = false;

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
    selectedBotCandles: [],
    isLoading: false,
    error: null,

    startPolling: () => {
        if (!pollingStopped) return;
        pollingStopped = false;
        const generation = ++pollingGeneration;
        currentPollInterval = BASE_POLL_INTERVAL;

        const scheduleNext = () => {
            if (pollingStopped || generation !== pollingGeneration) return;
            pollTimeoutId = setTimeout(async () => {
                if (pollingStopped || generation !== pollingGeneration) return;
                await get().fetchBots();
                scheduleNext();
            }, currentPollInterval);
        };

        // The first StrictMode mount is torn down synchronously. Schedule its
        // request so stopPolling can cancel it before it reaches the server.
        pollTimeoutId = setTimeout(async () => {
            await get().fetchBots();
            scheduleNext();
        }, 0);
    },

    stopPolling: () => {
        pollingStopped = true;
        pollingGeneration++;
        if (pollTimeoutId !== null) {
            clearTimeout(pollTimeoutId);
            pollTimeoutId = null;
        }
    },

    fetchBots: async () => {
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
                const data = await getBots(conn);
                settle(
                    conn.id,
                    data.bots.map(bot => ({ ...bot, connectionId: conn.id, connectionName: conn.name })),
                    { status: 'connected', lastSeen: Date.now(), uptimeSeconds: data.uptime_seconds },
                    normalizeStreamStatuses(data.streams),
                    {
                        account_balance: data.account_balance ?? null,
                        open_position_count: data.open_position_count === undefined ? 0 : data.open_position_count,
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
        selectAbortController?.abort();
        refreshAbortController?.abort();
        isRefreshing = false;

        set({ selectedBotDetail: null, selectedBotCandles: [], isLoading: true, error: null });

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
                getCandles(conn, pair, 0, 0, controller.signal, configName).then(candles => {
                    if (!controller.signal.aborted) set({ selectedBotCandles: candles });
                }),
            ]);
        } catch (err) {
            if (isAbortError(err)) return;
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

    refreshBot: async (connectionId: string, pair: string, configName?: string) => {
        if (selectAbortController && !selectAbortController.signal.aborted) return;
        if (isRefreshing) return;
        isRefreshing = true;

        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) {
            isRefreshing = false;
            return;
        }

        refreshAbortController?.abort();
        const controller = new AbortController();
        refreshAbortController = controller;

        try {
            const existing = get().selectedBotCandles;
            const lastTime = existing.length > 0 ? existing[existing.length - 1].time : 0;

            const [detail, newCandles] = await Promise.all([
                getBotDetail(conn, pair, controller.signal, configName),
                lastTime > 0
                    ? getCandles(conn, pair, 0, lastTime, controller.signal, configName)
                    : getCandles(conn, pair, 0, 0, controller.signal, configName)
            ]);

            if (controller.signal.aborted) return;
            const current = get().selectedBotDetail;
            if (!isCurrentBotSelection(current, pair, configName)) return;

            let merged: Candle[];
            if (lastTime > 0 && newCandles.length > 0) {
                const kept = existing.filter(c => c.time < lastTime);
                merged = [...kept, ...newCandles];
            } else if (newCandles.length > 0) {
                merged = newCandles;
            } else {
                merged = existing;
            }

            set({
                selectedBotDetail: detail,
                selectedBotCandles: merged,
                error: null,
                connectionStatuses: {
                    ...get().connectionStatuses,
                    [connectionId]: { status: 'connected', lastSeen: Date.now() },
                },
            });
        } catch (err) {
            if (isAbortError(err)) return;
            set({
                error: formatError(err),
                connectionStatuses: {
                    ...get().connectionStatuses,
                    [connectionId]: { status: 'error', error: formatError(err) },
                },
            });
        } finally {
            isRefreshing = false;
        }
    },

    cancelInflight: () => {
        selectAbortController?.abort();
        refreshAbortController?.abort();
        isRefreshing = false;
    },

    startBot: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await controlTrader(conn, 'start');
            const selected = get().selectedBotDetail;
            await get().fetchBots();
            if (selected) await get().refreshBot(connectionId, selected.status.pair, selected.status.config_name);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    stopBot: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await controlTrader(conn, 'stop');
            const selected = get().selectedBotDetail;
            await get().fetchBots();
            if (selected) await get().refreshBot(connectionId, selected.status.pair, selected.status.config_name);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    closePosition: async (connectionId: string, pair: string, strategyId?: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await controlBot(conn, pair, 'close_position', strategyId);
            await Promise.all([
                get().selectBot(connectionId, pair, strategyId),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    cancelAllOrders: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await apiCancelAllOrders(conn);
            // Refresh both bot detail and global data
            const { selectedBotDetail } = get();
            const pair = selectedBotDetail?.status.pair;
            if (pair) {
                await Promise.all([
                    get().refreshBot(connectionId, pair, selectedBotDetail.status.config_name),
                    get().fetchGlobalData(connectionId),
                ]);
            } else {
                await get().fetchGlobalData(connectionId);
            }
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    cancelPairOrders: async (connectionId: string, pair: string, strategyId?: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            const configName = strategyId ?? (get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined);
            await controlBot(conn, pair, 'cancel_all_orders', configName);
            await Promise.all([
                get().refreshBot(connectionId, pair, configName),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    cancelOrder: async (connectionId: string, pair: string, ids: { client_order_id?: string; order_id?: string }) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await apiCancelOrder(conn, pair, ids);
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await Promise.all([
                get().refreshBot(connectionId, pair, configName),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    cancelGridOrders: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await apiCancelGridOrders(conn);
            const { selectedBotDetail } = get();
            const pair = selectedBotDetail?.status.pair;
            await Promise.all([
                pair ? get().refreshBot(connectionId, pair, selectedBotDetail.status.config_name) : Promise.resolve(),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    closeAllPositions: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            await apiCloseAllPositions(conn);
            await Promise.all([
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    manualEntry: async (connectionId, pair, side, stakeAmount, leverage) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        try {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualEntry(conn, pair, {
                side,
                stake_amount: stakeAmount ?? null,
                leverage: leverage ?? null,
            }, configName);
            await Promise.all([
                get().refreshBot(connectionId, pair, configName),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    manualAdd: async (connectionId, pair, stakeAmount) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        try {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualAdd(conn, pair, { stake_amount: stakeAmount }, configName);
            await Promise.all([
                get().refreshBot(connectionId, pair, configName),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    manualReduce: async (connectionId, pair, amount) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;
        try {
            const configName = get().selectedBotDetail?.status.pair === pair
                ? get().selectedBotDetail?.status.config_name
                : undefined;
            await apiManualReduce(conn, pair, { amount }, configName);
            await Promise.all([
                get().refreshBot(connectionId, pair, configName),
                get().fetchGlobalData(connectionId),
            ]);
        } catch (err) {
            set({ error: formatError(err) });
        }
    },

    clearError: () => set({ error: null }),

    globalPositions: [],
    globalTrades: [],
    globalTradesConnectionId: null,
    globalGridOrders: [],

    fetchGlobalData: async (connectionId: string) => {
        const conn = useConnectionStore.getState().connections.find(c => c.id === connectionId);
        if (!conn) return;

        try {
            const [positions, gridOrders] = await Promise.all([
                getAllPositions(conn),
                getAllGridOrders(conn)
            ]);
            set({ globalPositions: positions, globalGridOrders: gridOrders });
        } catch (err) {
            if (isAbortError(err)) return;
            console.error("Failed to fetch global data", err);
        }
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
