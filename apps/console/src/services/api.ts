import type { ChartCapabilities, ChartPage, ChartCalculation, ChartSpec } from '../types';
import axios, { type AxiosInstance } from 'axios';
import type { BotDetail, ControlAction, ManualEntryRequest, ManualAddRequest, ManualReduceRequest, CapitalPageData, CostReconcileStatus, ManualSection, ManualExitLevel, ManualInstrumentRow, ManualQuote, ManualRiskEvent, ManualClosedPosition, EntryBlock, Candle } from '../types';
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
/**
 * Bars a chart is first drawn from, before the rest of `INITIAL_CANDLE_LIMIT`
 * is laid in front of them. A screen is about 160 bars; a third of the window
 * is a third of the transfer, which on a live bot was a third to a half of
 * the time the first chart waited for.
 */
export const FIRST_PAINT_CANDLE_LIMIT = 300;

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

export const getVenue = async (connection: BotConnection, signal?: AbortSignal): Promise<import('../types').VenueFacts> => {
    const api = getApi(connection);
    const response = await api.get('/venue', { signal });
    return response.data;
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
    includeTrades?: 'step1',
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

// The operator's own holdings (owner `manual`), apart from every strategy

/** The reserved owner manual holdings are kept under; orders naming it belong to no strategy. */
export const MANUAL_OWNER = 'manual';

export const getManual = async (connection: BotConnection, signal?: AbortSignal): Promise<ManualSection> => {
    const response = await getApi(connection).get('/manual', { signal });
    return response.data;
};

export const searchManualInstruments = async (
    connection: BotConnection, query: string, signal?: AbortSignal,
): Promise<ManualInstrumentRow[]> => {
    const response = await getApi(connection).get('/manual/instruments', { params: { q: query }, signal });
    return response.data;
};

export const getManualQuote = async (connection: BotConnection, instrument: string, signal?: AbortSignal): Promise<ManualQuote> => {
    const response = await getApi(connection).get('/manual/quote', { params: { instrument }, signal });
    return response.data;
};

export const getManualCandles = async (
    connection: BotConnection, instrument: string, timeframe: string, limit = 300, signal?: AbortSignal,
): Promise<Candle[]> => {
    const response = await getApi(connection).get('/manual/candles', { params: { instrument, timeframe, limit }, signal });
    return response.data;
};

export const getManualRisk = async (connection: BotConnection, positionId: number, signal?: AbortSignal): Promise<ManualRiskEvent[]> => {
    const response = await getApi(connection).get('/manual/risk', { params: { position_id: positionId }, signal });
    return response.data;
};

export const getManualHistory = async (connection: BotConnection, signal?: AbortSignal): Promise<ManualClosedPosition[]> => {
    const response = await getApi(connection).get('/manual/history', { signal });
    return response.data;
};

export const getEntryBlocks = async (connection: BotConnection, signal?: AbortSignal): Promise<EntryBlock[]> => {
    const response = await getApi(connection).get('/entry_blocks', { signal });
    return response.data;
};

/** One closing level as an order states it: share of the fill (`size`), or omitted for Full. */
export interface ExitLevelInput {
    role: 'tp' | 'sl';
    kind: 'limit' | 'market';
    price: number;
    size?: number;
}

export type ManualOrderCommand =
    | { action: 'manual_entry'; side: 'long' | 'short'; amount: number; order_type?: 'market' | 'limit'; price?: number; leverage?: number; exits?: ExitLevelInput[] }
    | { action: 'manual_add'; amount: number; order_type?: 'market' | 'limit'; price?: number; exits?: ExitLevelInput[] }
    | { action: 'manual_reduce'; amount: number }
    | { action: 'close_position' };

export const sendManualOrder = async (connection: BotConnection, pair: string, order: ManualOrderCommand): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { ...order, instrument_id: pair, strategy_id: MANUAL_OWNER });

export const cancelManualOrder = async (connection: BotConnection, clientOrderId: string): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'cancel_order', strategy_id: MANUAL_OWNER, client_order_id: clientOrderId });

/** Add a closing level, or move or resize one by its id. */
export const setManualExit = async (
    connection: BotConnection, pair: string, level: ExitLevelInput & { exit_id?: string },
): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'manual_exit_set', instrument_id: pair, ...level });

export const removeManualExit = async (connection: BotConnection, pair: string, exitId: string): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'manual_exit_remove', instrument_id: pair, exit_id: exitId });

/** Cancel the exact observed account exit; the server rechecks identity and ownership. */
export const cancelVenueExit = async (connection: BotConnection, pair: string, level: ManualExitLevel): Promise<unknown> => {
    if (level.source !== 'venue' || !level.venue_order_id) throw new Error('Venue order identity is unavailable. Refresh the position.');
    return sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'manual_venue_exit_cancel', instrument_id: pair,
        venue_order_id: level.venue_order_id, client_order_id: level.client_order_id || undefined,
        cancel_fingerprint: level.cancel_fingerprint, order_family: level.order_family,
    });
};

export interface AccountOrderPage { status: 'ready' | 'not-recorded'; orders: import('../types').AccountOrderObservation[]; next_cursor: string | null }
export const getAccountOrderPage = async (connection: BotConnection, cursor?: string, signal?: AbortSignal): Promise<AccountOrderPage> => {
    const {data} = await getApi(connection).get('/manual/account-orders', {params: {limit: 100, cursor}, signal});
    return data;
};
export const cancelAccountOrder = async (connection: BotConnection, order: import('../types').AccountOrderObservation): Promise<unknown> => {
    if (!order.cancel_fingerprint) throw new Error('Refresh: reviewed order identity is unavailable.');
    return sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'manual_venue_order_cancel', instrument_id: order.instrument_id,
        venue_order_id: order.venue_order_id, client_order_id: order.client_order_id || undefined,
        order_family: order.order_family, cancel_fingerprint: order.cancel_fingerprint,
    });
};

export const watchInstrument = async (connection: BotConnection, pair: string, watch: boolean): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'manual_watch', instrument_id: pair, watch });

/**
 * Book an unexplained difference as the operator's own -- or, naming a
 * strategy, as that strategy's, which then plans from it. `residual` is the
 * signed quantity the screen showed; the run reads the account again and
 * refuses if it is no longer that (compare-and-set). No order is sent.
 */
export const adoptResidual = async (
    connection: BotConnection, pair: string, residual: number, strategyId?: string,
): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, {
        action: 'adopt_residual',
        instrument_id: pair,
        side: residual > 0 ? 'long' : 'short',
        amount: Math.abs(residual),
        ...(strategyId ? { strategy_id: strategyId } : {}),
    });

/**
 * Resume a portfolio strategy's target that stopped short -- halted, or
 * waiting for the next session -- planned again from what the strategy holds.
 */
export const resumePortfolio = async (connection: BotConnection, strategyId: string): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'resume_portfolio', strategy_id: strategyId });

/** Forget the operator's holding of one instrument. No order is sent. */
export const releaseManual = async (connection: BotConnection, pair: string): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'release_manual', instrument_id: pair });

export interface EntryBlockInput {
    scope: 'bot' | 'instrument' | 'strategy';
    target?: string;
    starts_at?: string;
    ends_at?: string;
    duration_seconds?: number;
    cancel_pending: boolean;
    include_operator: boolean;
    reason?: string;
}

export const blockEntries = async (connection: BotConnection, block: EntryBlockInput): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'block_entries', ...block });

export const liftEntryBlock = async (connection: BotConnection, blockId: number, reason?: string): Promise<unknown> =>
    sendOperatorCommand(getApi(connection, 'engine'), connection, { action: 'lift_entry_block', block_id: blockId, reason });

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

/** A portfolio strategy's current rebalance, as its checkpoint holds it. */
export interface PortfolioRebalance {
    status?: 'RUNNING' | 'INCOMPLETE' | 'COMPLETE';
    reason?: string | null;
    /** Stopped until the operator resumes it (see the portfolio rebalance guide). */
    halted?: boolean;
    /** Waiting for the next session, after a quote at the ceiling went unfilled. */
    carried?: { session: string; orders: string[] };
    retry_at?: string | null;
    progress?: { unfinished_symbols?: string[] };
}

export interface UniverseResponse {
    strategy_id?: string;
    strategies?: string[];
    entries: UniverseEntry[];
    last_rebalance: PortfolioRebalance | null;
    cached_pairs: number;
    open_positions: number;
    availability?: { selection?: string };
}

export const getUniverse = async (connection: BotConnection, signal?: AbortSignal, config?: string): Promise<UniverseResponse> => {
    const api = getApi(connection);
    const response = await api.get('/universe', { signal, params: config ? { config } : undefined });
    return response.data;
};

export const getManualChartCapabilities = async (connection: BotConnection, instrument: string, signal?: AbortSignal): Promise<ChartCapabilities> => {
    const response = await getApi(connection).get('/manual/chart/capabilities', { params: { instrument }, signal });
    return response.data;
};
export const getManualChartPage = async (connection: BotConnection, instrument: string, timeframe: string, before?: number, signal?: AbortSignal): Promise<ChartPage> => {
    const response = await getApi(connection).get('/manual/chart/candles', { params: { instrument, timeframe, before, limit: 300 }, signal });
    return response.data;
};
export const getManualChartIndicators = async (connection: BotConnection, instrument: string, timeframe: string, start: number, end: number, specs: ChartSpec[], signal?: AbortSignal): Promise<ChartCalculation> => {
    const response = await getApi(connection).get('/manual/chart/indicators', { params: { instrument, timeframe, start, end, specs: JSON.stringify(specs) }, signal, timeout: 30_000 });
    return response.data;
};

export const getManualChartFills = async (connection: BotConnection, instrument: string, start: number, end: number, signal?: AbortSignal): Promise<import('../types').ManualFillPage> => {
    const response = await getApi(connection).get('/manual/chart/fills', { params: { instrument, start, end, limit: 1000 }, signal });
    return response.data;
};
