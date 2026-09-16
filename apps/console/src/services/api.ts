import axios, { type AxiosInstance } from 'axios';
import type { BotDetail, ControlCommand, ControlAction, ManualEntryRequest, ManualAddRequest, ManualReduceRequest } from '../types';
import type { BotConnection } from '../store/connectionStore';
import { normalizeStreamStatuses } from '../utils/streamStatus';
import { sendOperatorCommand } from './operatorCommands';

// Cache axios instances per connection (keyed by id + url + credentials)
const apiCache = new Map<string, AxiosInstance>();
const compatibilityConnections = new Set<string>();
const connectedApis = new Set<string>();
const connectionProbes = new Map<string, Promise<unknown>>();

function getCacheKey(connection: BotConnection): string {
    return `${connection.id}:${connection.url}:${connection.username ?? ''}:${connection.password ?? ''}`;
}

const getApi = (connection: BotConnection, compatibility = compatibilityConnections.has(getCacheKey(connection))): AxiosInstance => {
    const key = `${getCacheKey(connection)}:${compatibility ? "ohlryn" : "legacy"}`;
    const cached = apiCache.get(key);
    if (cached) return cached;

    const baseUrl = connection.url.replace(/\/$/, '') + (compatibility ? '/api/v1/vector' : '/api/v1');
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
    for (const key of connectedApis) {
        if (key.startsWith(`${connectionId}:`)) connectedApis.delete(key);
    }
    for (const key of connectionProbes.keys()) {
        if (key.startsWith(`${connectionId}:`)) connectionProbes.delete(key);
    }
    for (const key of compatibilityConnections) {
        if (key.startsWith(`${connectionId}:`)) compatibilityConnections.delete(key);
    }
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

export const getBots = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').BotsResponse> => {
    const api = getApi(connection);
    try {
        const response = await api.get('/bots', { signal });
        const body = asBotsResponse(response.data, connection.url);
        connectedApis.add(getCacheKey(connection));
        return body;
    } catch (error) {
        // Only a missing legacy route permits negotiation. Never retry auth failures
        // or mutations against a different API, and retain the saved connection.
        if (!axios.isAxiosError(error) || error.response?.status !== 404
            || compatibilityConnections.has(getCacheKey(connection))) throw error;
        const response = await getApi(connection, true).get('/bots', { signal });
        const body = asBotsResponse(response.data, connection.url);
        compatibilityConnections.add(getCacheKey(connection));
        connectedApis.add(getCacheKey(connection));
        return body;
    }
};

// Deep links and controls can run before the dashboard poll. Discover the
// read API once first; a mutation is never replayed to negotiate a backend.
async function getConnectedApi(connection: BotConnection): Promise<AxiosInstance> {
    const key = getCacheKey(connection);
    if (!connectedApis.has(key)) {
        let probe = connectionProbes.get(key);
        if (!probe) {
            probe = getBots(connection).finally(() => connectionProbes.delete(key));
            connectionProbes.set(key, probe);
        }
        await probe;
    }
    return getApi(connection);
}

export const getBotDetail = async (
    connection: BotConnection,
    pair: string,
    signal?: AbortSignal,
    configName?: string,
): Promise<BotDetail> => {
    const api = await getConnectedApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = configName ? { config: configName } : undefined;
    const response = await api.get(`/${encodedPair}/detail`, { signal, params });
    return response.data;
};

export const controlTrader = async (connection: BotConnection, action: 'start' | 'stop'): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action });
    }
    const response = await api.post('/control', { action });
    return response.data;
};

export const controlBot = async (
    connection: BotConnection,
    pair: string,
    action: ControlAction,
    strategyId?: string,
): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        if (action === "start" || action === "stop") throw new Error("Use the connection control to start or stop trading.");
        return sendOperatorCommand(getApi(connection, false), connection, { action, instrument_id: pair, strategy_id: strategyId });
    }
    const encodedPair = encodeURIComponent(pair);
    const command: ControlCommand = strategyId ? { action, strategy_id: strategyId } : { action };
    const params = strategyId ? { config: strategyId } : undefined;
    const response = await api.post(`/${encodedPair}/control`, command, { params });
    return response.data;
};

export const getCandles = async (
    connection: BotConnection,
    pair: string,
    limit: number = 1000,
    since: number = 0,
    signal?: AbortSignal,
    configName?: string,
): Promise<import('../types').Candle[]> => {
    const api = await getConnectedApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = new URLSearchParams(since > 0 ? { since: String(since) } : { limit: String(limit) });
    if (configName) params.set('config', configName);
    const response = await api.get(`/${encodedPair}/candles?${params.toString()}`, { signal });
    return response.data;
};

export const getTrades = async (
    connection: BotConnection,
    pair: string,
    limit: number = 100,
    configName?: string,
    signal?: AbortSignal,
): Promise<import('../types').TradeHistory[]> => {
    const api = await getConnectedApi(connection);
    const encodedPair = encodeURIComponent(pair);
    const params = new URLSearchParams({ limit: String(limit) });
    if (configName) params.set('config', configName);
    const response = await api.get(`/${encodedPair}/trades?${params.toString()}`, { signal });
    return response.data;
};

export const getAllPositions = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').Position[]> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/positions', { signal });
    return response.data;
};

export const getAllTrades = async (connection: BotConnection, limit: number = 100, signal?: AbortSignal): Promise<import('../types').TradeHistory[]> => {
    const api = await getConnectedApi(connection);
    const response = await api.get(`/trades?limit=${limit}`, { signal });
    return response.data;
};

export const getAllGridOrders = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').GridOrder[]> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/grid_orders', { signal });
    return response.data;
};

export const cancelOrder = async (
    connection: BotConnection,
    pair: string,
    ids: { client_order_id?: string; order_id?: string },
): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "cancel_order", instrument_id: pair, client_order_id: ids.client_order_id, venue_order_id: ids.order_id });
    }
    const response = await api.post('/cancel_order', { pair, ...ids });
    return response.data;
};

export const cancelAllOrders = async (connection: BotConnection): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "cancel_all_orders" });
    }
    const response = await api.post('/cancel_all_orders');
    return response.data;
};

export const cancelGridOrders = async (connection: BotConnection): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "cancel_grid_orders" });
    }
    const response = await api.post('/cancel_grid_orders');
    return response.data;
};

export const closeAllPositions = async (connection: BotConnection): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "close_all_positions" });
    }
    const response = await api.post('/close_all_positions');
    return response.data;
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
    const api = await getConnectedApi(connection);
    const params = new URLSearchParams();
    filters.pairs?.forEach(pair => params.append('pair', pair));
    filters.strategyIds?.forEach(strategyId => params.append('strategy_id', strategyId));
    const response = await api.get('/performance', {
        params,
        signal,
    });
    return response.data;
};

export const getStrategyInfo = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').StrategyInfo[]> => {
    const api = await getConnectedApi(connection);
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
    const api = await getConnectedApi(connection);
    const params = new URLSearchParams({ limit: String(limit), cursor: String(cursor) });
    if (level) params.set('level', level);
    const response = await api.get(`/logs?${params.toString()}`, { signal });
    return response.data;
};

export const getStreamStatus = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').StreamStatus[]> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/streams/status', { signal });
    return normalizeStreamStatuses(response.data);
};

export const getBalance = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').AccountBalance | null> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/balance', { signal });
    return response.data;
};

/** Fetch all strategies' risk status for a connection. Returns an array. */
export const getRiskStatus = async (
    connection: BotConnection,
    signal?: AbortSignal,
): Promise<import('../types').RiskStatus[]> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/risk_status', { signal });
    return response.data;
};

/** Fetch risk status for a specific config (pair-filtered). Returns a single object. */
export const getRiskStatusByConfig = async (
    connection: BotConnection,
    config: string,
    pair?: string,
    includeTrades?: 'step1' | 'step2' | 'both',
    signal?: AbortSignal,
): Promise<import('../types').RiskStatus> => {
    const api = await getConnectedApi(connection);
    const params = new URLSearchParams({ config });
    if (pair) params.set('pair', pair);
    if (includeTrades) params.set('include_trades', includeTrades);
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
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "manual_entry", instrument_id: pair, strategy_id: configName, side: request.side, stake_amount: request.stake_amount ?? undefined, leverage: request.leverage ?? undefined });
    }
    const encodedPair = encodeURIComponent(pair);
    const params = configName ? { config: configName } : undefined;
    const response = await api.post(`/${encodedPair}/manual_entry`, request, { params });
    return response.data;
};

export const manualAdd = async (
    connection: BotConnection,
    pair: string,
    request: ManualAddRequest,
    configName?: string,
): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "manual_add", instrument_id: pair, strategy_id: configName, ...request });
    }
    const encodedPair = encodeURIComponent(pair);
    const params = configName ? { config: configName } : undefined;
    const response = await api.post(`/${encodedPair}/manual_add`, request, { params });
    return response.data;
};

export const manualReduce = async (
    connection: BotConnection,
    pair: string,
    request: ManualReduceRequest,
    configName?: string,
): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: "manual_reduce", instrument_id: pair, strategy_id: configName, ...request });
    }
    const encodedPair = encodeURIComponent(pair);
    const params = configName ? { config: configName } : undefined;
    const response = await api.post(`/${encodedPair}/manual_reduce`, request, { params });
    return response.data;
};

// ── Cross-Sectional (sampletrend) ──

export interface UniverseEntry {
    pair: string;
    score: number | null;
    side: string | null;
    is_position: boolean;
    sl_exited: boolean | null;
    unrealized_pnl_pct: number | null;
    avg_dollar_volume: number | null;
}

export interface UniverseResponse {
    strategy_id?: string;
    strategies?: string[];
    entries: UniverseEntry[];
    rebal_date: string | null;
    next_rebalance: string | null;
    last_rebalance: string | null;
    rebalance_period_days: number | null;
    rebalanced_today: boolean | null;
    cached_pairs: number;
    open_positions: number;
    availability?: { selection?: string; rebalance?: string; stop_loss_exits?: string };
}

export const getUniverse = async (connection: BotConnection, signal?: AbortSignal, config?: string): Promise<UniverseResponse> => {
    const api = await getConnectedApi(connection);
    const response = await api.get('/universe', { signal, params: config ? { config } : undefined });
    return response.data;
};

export const triggerRebalance = async (connection: BotConnection, config?: string): Promise<unknown> => {
    const api = await getConnectedApi(connection);
    if (compatibilityConnections.has(getCacheKey(connection))) {
        return sendOperatorCommand(getApi(connection, false), connection, { action: 'force_rebalance', strategy_id: config });
    }
    const response = await api.post('/rebalance');
    return response.data;
};
