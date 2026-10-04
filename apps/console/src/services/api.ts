import axios, { type AxiosInstance } from 'axios';
import type { BotDetail, ControlAction, ManualEntryRequest, ManualAddRequest, ManualReduceRequest, CapitalPageData, CostReconcileStatus } from '../types';
import type { ManualCashFlowEventInput } from './operatorCommands';
import type { BotConnection } from '../store/connectionStore';
import { normalizeStreamStatuses } from '../utils/streamStatus';
import { sendOperatorCommand } from './operatorCommands';
import { shareInFlight, type ShareOptions } from './inFlight';

// Cache axios instances per connection (keyed by id + url + credentials)
const apiCache = new Map<string, AxiosInstance>();
/**
 * The two surfaces one bot serves, and what each is for.
 *
 * `engine` is the versioned observation API and the operator command inbox --
 * public, stable, and where `POST /api/v1/commands` lives. `console` is this
 * screen's own read views, which are not a public promise and move when the
 * screen moves.
 *
 * There is no negotiation. There used to be: a boolean chose between these
 * routes and the pre-Ohlryn bot API, so every connection paid a 404 to discover
 * which it was talking to and every control carried a second implementation for
 * the other answer. This console ships from the same repository as the bot it
 * reads, so the surface is known rather than found, and a bot that does not
 * serve it is a bot to deploy rather than one to guess at.
 */
const SURFACE = { engine: '/api/v1', console: '/api/v1/console' } as const;

type Surface = keyof typeof SURFACE;


function getCacheKey(connection: BotConnection): string {
    return `${connection.id}:${connection.url}:${connection.username ?? ''}:${connection.password ?? ''}`;
}

const getApi = (connection: BotConnection, surface: Surface = 'console'): AxiosInstance => {
    const key = `${getCacheKey(connection)}:${surface}`;
    const cached = apiCache.get(key);
    if (cached) return cached;

    const baseUrl = connection.url.replace(/\/$/, '') + SURFACE[surface];
    const instance = axios.create({
        baseURL: baseUrl,
        timeout: 10_000,
        auth: (connection.username && connection.password) ? {
            username: connection.username,
            password: connection.password
        } : undefined
    });

    apiCache.set(key, instance);
    return instance;
};

/** Remove cached instance when a connection is deleted or updated. */
export const invalidateApiCache = (connectionId: string) => {
    for (const key of apiCache.keys()) {
        if (key.startsWith(`${connectionId}:`)) {
            apiCache.delete(key);
        }
    }
};

/**
 * A `/bots` body, or a refusal naming what answered instead.
 *
 * Both negotiation paths go through this. Only the compatibility path used to
 * check, and that left the first attempt accepting whatever returned 200 --
 * including this app's own `index.html`, which is what a base URL missing its
 * scheme resolves to: `host:port/api/v1/bots` is a *relative* path, so the
 * request never leaves the page's own origin and the SPA fallback answers it.
 * The connection was then saved as working and failed later, far from the
 * input that caused it.
 */
const asBotsResponse = (data: unknown, url: string): import('../types').BotsResponse => {
    const bots = (data as { bots?: unknown } | null)?.bots;
    if (!Array.isArray(bots)) {
        throw new Error(
            `${url} did not answer with a bot list. Check that the URL points at a bot's API and includes http:// or https://.`,
        );
    }
    return data as import('../types').BotsResponse;
};

export const getBots = (connection: BotConnection, signal?: AbortSignal, share?: Omit<ShareOptions, 'signal'>): Promise<import('../types').BotsResponse> =>
    shareInFlight(`bots:${getCacheKey(connection)}`, async requestSignal => {
        const response = await getApi(connection).get('/bots', { signal: requestSignal });
        return asBotsResponse(response.data, connection.url);
    }, { signal, ...share });

export const getBotDetail = async (
    connection: BotConnection,
    pair: string,
    signal?: AbortSignal,
    configName?: string,
): Promise<BotDetail> => {
    const api = getApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = configName ? { config: configName } : undefined;
    const response = await api.get(`/${encodedPair}/detail`, { signal, params });
    return response.data;
};

export const controlTrader = async (connection: BotConnection, action: 'start' | 'stop'): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action });
};

export const controlBot = async (
    connection: BotConnection,
    pair: string,
    action: ControlAction,
    strategyId?: string,
): Promise<unknown> => {
    if (action === "start" || action === "stop") throw new Error("Use the connection control to start or stop trading.");
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action, instrument_id: pair, strategy_id: strategyId });
};

/** Bars a chart opens with. `limit=0` asks for the whole retained window -- up to 5,000 bars, hundreds of KB -- which a first look does not need. */
export const INITIAL_CANDLE_LIMIT = 1000;

export const getCandles = async (
    connection: BotConnection,
    pair: string,
    limit: number = INITIAL_CANDLE_LIMIT,
    since: number = 0,
    signal?: AbortSignal,
    configName?: string,
): Promise<import('../types').Candle[]> => {
    const api = getApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = new URLSearchParams(since > 0 ? { since: String(since) } : { limit: String(limit) });
    if (configName) params.set('config', configName);
    const response = await api.get(`/${encodedPair}/candles?${params.toString()}`, { signal });
    return response.data;
};

/**
 * A scroll-back page of candles: `[start, end)`, memory with indicators where
 * retained, the run's stored seed file (no indicators) before that. A
 * different request shape from `getCandles`' `since`/`limit` -- the server
 * answers it with `{candles, truncated}` rather than a bare array.
 */
export const getCandlesPeriod = async (
    connection: BotConnection,
    pair: string,
    start: number,
    end: number,
    configName?: string,
    signal?: AbortSignal,
): Promise<{ candles: import('../types').Candle[]; truncated: boolean }> => {
    const api = getApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = new URLSearchParams({ start: String(start), end: String(end) });
    if (configName) params.set('config', configName);
    const response = await api.get(`/${encodedPair}/candles?${params.toString()}`, { signal });
    const data = response.data;
    // A server that does not know `start`/`end` ignores them rather than
    // rejecting the request, and answers in its old shape -- a bare array --
    // not the wrapper this mode expects. Normalized here, once, rather than
    // every caller having to guard against both shapes.
    return Array.isArray(data) ? { candles: data, truncated: false } : data;
};

export const getTrades = async (
    connection: BotConnection,
    pair: string,
    limit: number = 100,
    configName?: string,
    signal?: AbortSignal,
    start?: number,
    end?: number,
): Promise<import('../types').TradeHistory[]> => {
    const api = getApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = new URLSearchParams({ limit: String(limit) });
    if (configName) params.set('config', configName);
    if (start !== undefined) params.set('start', String(start));
    if (end !== undefined) params.set('end', String(end));
    const response = await api.get(`/${encodedPair}/trades?${params.toString()}`, { signal });
    return response.data;
};

export const getAllPositions = (connection: BotConnection, signal?: AbortSignal, share?: Omit<ShareOptions, 'signal'>): Promise<import('../types').Position[]> =>
    shareInFlight(`positions:${getCacheKey(connection)}`, async requestSignal => {
        const response = await getApi(connection).get('/positions', { signal: requestSignal });
        return response.data;
    }, { signal, ...share });

export const getAllTrades = async (connection: BotConnection, limit: number = 100, signal?: AbortSignal): Promise<import('../types').TradeHistory[]> => {
    const api = getApi(connection);
    const response = await api.get(`/trades?limit=${limit}`, { signal });
    return response.data;
};

export const getAllGridOrders = (connection: BotConnection, signal?: AbortSignal, share?: Omit<ShareOptions, 'signal'>): Promise<import('../types').GridOrder[]> =>
    shareInFlight(`grid_orders:${getCacheKey(connection)}`, async requestSignal => {
        const response = await getApi(connection).get('/grid_orders', { signal: requestSignal });
        return response.data;
    }, { signal, ...share });

export const cancelOrder = async (
    connection: BotConnection,
    pair: string,
    ids: { client_order_id?: string; order_id?: string },
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "cancel_order", instrument_id: pair, client_order_id: ids.client_order_id, venue_order_id: ids.order_id });
};

export const cancelAllOrders = async (connection: BotConnection): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "cancel_all_orders" });
};

export const cancelGridOrders = async (connection: BotConnection): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "cancel_grid_orders" });
};

export const closeAllPositions = async (connection: BotConnection): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "close_all_positions" });
};

export interface PerformanceFilters {
    pairs?: string[];
    strategyIds?: string[];
}

export const getPerformance = async (
    connection: BotConnection,
    filters: PerformanceFilters = {},
    signal?: AbortSignal,
): Promise<import('../types').PerformanceData> => {
    const api = getApi(connection);
    const params = new URLSearchParams();
    filters.pairs?.forEach(pair => params.append('pair', pair));
    filters.strategyIds?.forEach(strategyId => params.append('strategy_id', strategyId));
    const response = await api.get('/performance', {
        params,
        signal,
    });
    return response.data;
};

export const getCapital = async (
    connection: BotConnection,
    signal?: AbortSignal,
): Promise<CapitalPageData> => {
    const api = getApi(connection);
    const response = await api.get('/capital', { signal });
    return response.data;
};

export const getCostReconcileStatus = async (
    connection: BotConnection,
    signal?: AbortSignal,
): Promise<CostReconcileStatus> => {
    const api = getApi(connection);
    const response = await api.get('/cost_reconcile/status', { signal });
    return response.data;
};

export const getStrategyInfo = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').StrategyInfo[]> => {
    const api = getApi(connection);
    const response = await api.get('/strategy/info', { signal });
    return response.data;
};

export const getLogs = async (
    connection: BotConnection,
    limit: number = 500,
    cursor: number = 0,
    level?: string,
    signal?: AbortSignal,
): Promise<import('../types').LogResponse> => {
    const api = getApi(connection);
    const params = new URLSearchParams({ limit: String(limit), cursor: String(cursor) });
    if (level) params.set('level', level);
    const response = await api.get(`/logs?${params.toString()}`, { signal });
    return response.data;
};

export const getStreamStatus = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').StreamStatus[]> => {
    const api = getApi(connection);
    const response = await api.get('/streams/status', { signal });
    return normalizeStreamStatuses(response.data);
};

export const getBalance = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').AccountBalance | null> => {
    const api = getApi(connection);
    const response = await api.get('/balance', { signal });
    return response.data;
};

/** Fetch all strategies' risk status for a connection. Returns an array. */
export const getRiskStatus = (
    connection: BotConnection,
    signal?: AbortSignal,
): Promise<import('../types').RiskStatus[]> =>
    shareInFlight(`risk_status:${getCacheKey(connection)}`, async requestSignal => {
        const response = await getApi(connection).get('/risk_status', { signal: requestSignal });
        return response.data;
    }, { signal });

/** Fetch risk status for a specific config (pair-filtered). Returns a single object. */
export const getRiskStatusByConfig = async (
    connection: BotConnection,
    config: string,
    pair?: string,
    includeTrades?: 'step1' | 'step2' | 'both',
    signal?: AbortSignal,
    start?: number,
    end?: number,
): Promise<import('../types').RiskStatus> => {
    const api = getApi(connection);
    const params = new URLSearchParams({ config });
    if (pair) params.set('pair', pair);
    if (includeTrades) params.set('include_trades', includeTrades);
    if (start !== undefined) params.set('start', String(start));
    if (end !== undefined) params.set('end', String(end));
    const response = await api.get(`/risk_status?${params.toString()}`, { signal });
    return response.data;
};

// Manual Trading API

export const manualEntry = async (
    connection: BotConnection,
    pair: string,
    request: ManualEntryRequest,
    configName?: string,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "manual_entry", instrument_id: pair, strategy_id: configName, side: request.side, stake_amount: request.stake_amount ?? undefined, leverage: request.leverage ?? undefined });
};

export const manualAdd = async (
    connection: BotConnection,
    pair: string,
    request: ManualAddRequest,
    configName?: string,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "manual_add", instrument_id: pair, strategy_id: configName, ...request });
};

export const manualReduce = async (
    connection: BotConnection,
    pair: string,
    request: ManualReduceRequest,
    configName?: string,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, { action: "manual_reduce", instrument_id: pair, strategy_id: configName, ...request });
};

// Manual Cash-Flow Log (Capital page)

export interface ManualCashFlowWindowInput {
    observed_from: string;
    observed_to: string;
    flows: ManualCashFlowEventInput[];
    note?: string;
}

export const addManualCashFlowWindow = async (
    connection: BotConnection,
    window: ManualCashFlowWindowInput,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'manual_cash_flow_add',
        ...window,
    });
};

export const editManualCashFlowWindow = async (
    connection: BotConnection,
    windowId: number,
    window: ManualCashFlowWindowInput,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'manual_cash_flow_edit',
        window_id: windowId,
        ...window,
    });
};

export const deleteManualCashFlowWindow = async (
    connection: BotConnection,
    windowId: number,
): Promise<unknown> => {
    return sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'manual_cash_flow_delete',
        window_id: windowId,
    });
};

// ── Cross-Sectional (sampletrend) ──

export interface UniverseEntry {
    pair: string;
    score: number | null;
    side: string | null;
    is_position: boolean;
    avg_dollar_volume: number | null;
}

export interface UniverseResponse {
    strategy_id?: string;
    strategies?: string[];
    entries: UniverseEntry[];
    last_rebalance: string | null;
    cached_pairs: number;
    open_positions: number;
    availability?: { selection?: string };
}

export const getUniverse = async (connection: BotConnection, signal?: AbortSignal, config?: string): Promise<UniverseResponse> => {
    const api = getApi(connection);
    const response = await api.get('/universe', { signal, params: config ? { config } : undefined });
    return response.data;
};
