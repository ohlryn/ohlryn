import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BotsResponse, GridOrder, Position } from '../types';
import { setPageVisibility } from '../test/pageVisibility';

const getBots = vi.fn();
const getBotDetail = vi.fn();
const getCandles = vi.fn();
const getCandlesPeriod = vi.fn();
const getAllPositions = vi.fn();
const getAllGridOrders = vi.fn();
const closeAllPositions = vi.fn();
const controlBot = vi.fn();
const manualEntry = vi.fn();
vi.mock('../services/api', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../services/api')>()),
    controlBot: (...args: unknown[]) => controlBot(...args),
    manualEntry: (...args: unknown[]) => manualEntry(...args),
    getAllPositions: (...args: unknown[]) => getAllPositions(...args),
    getAllGridOrders: (...args: unknown[]) => getAllGridOrders(...args),
    closeAllPositions: (...args: unknown[]) => closeAllPositions(...args),
    getBots: (...args: unknown[]) => getBots(...args),
    getCandles: (...args: unknown[]) => getCandles(...args),
    getCandlesPeriod: (...args: unknown[]) => getCandlesPeriod(...args),
    getBotDetail: (...args: unknown[]) => getBotDetail(...args),
}));

const { useBotStore } = await import('./botStore');
const { useConnectionStore } = await import('./connectionStore');

const connection = (id: string) => ({ id, name: id, url: `http://${id}` });
const response = (pair: string): BotsResponse => ({
    bots: [{ pair, config_name: 'c', is_running: true } as BotsResponse['bots'][number]],
    streams: [],
    account_balance: null,
    open_position_count: 0,
    uptime_seconds: 1,
} as unknown as BotsResponse);

function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

describe('fetchBots', () => {
    beforeEach(() => {
        getBots.mockReset();
        useBotStore.setState({ bots: [], connectionStatuses: {}, streamStatuses: {}, accountSummaries: {} });
        useConnectionStore.setState({ connections: [connection('fast'), connection('slow')] });
    });

    it('shows each connection as soon as it answers instead of waiting for the slowest', async () => {
        // A bot whose event loop is busy answered /bots in 4.7s and held every
        // other connection's cards back for as long.
        const slow = deferred<BotsResponse>();
        getBots.mockImplementation((conn: { id: string }) =>
            conn.id === 'fast' ? Promise.resolve(response('FAST')) : slow.promise);

        const done = useBotStore.getState().fetchBots();
        await vi.waitFor(() => expect(useBotStore.getState().bots.map(b => b.pair)).toEqual(['FAST']));
        expect(useBotStore.getState().connectionStatuses.fast?.status).toBe('connected');
        expect(useBotStore.getState().connectionStatuses.slow).toBeUndefined();

        slow.resolve(response('SLOW'));
        await done;
        expect(useBotStore.getState().bots.map(b => b.pair).sort()).toEqual(['FAST', 'SLOW']);
    });

    it('keeps a slow connection on screen until its next answer, and drops what failed or was removed', async () => {
        getBots.mockImplementation((conn: { id: string }) => Promise.resolve(response(conn.id.toUpperCase())));
        await useBotStore.getState().fetchBots();

        const slow = deferred<BotsResponse>();
        getBots.mockImplementation((conn: { id: string }) =>
            conn.id === 'fast' ? Promise.reject(new Error('boom')) : slow.promise);
        const done = useBotStore.getState().fetchBots();
        await vi.waitFor(() => expect(useBotStore.getState().connectionStatuses.fast?.status).toBe('error'));
        expect(useBotStore.getState().bots.map(b => b.pair)).toEqual(['SLOW']);

        useConnectionStore.setState({ connections: [connection('fast')] });
        slow.resolve(response('SLOW'));
        await done;
        expect(useBotStore.getState().bots).toEqual([]);
        expect(useBotStore.getState().connectionStatuses.slow).toBeUndefined();
        expect(useBotStore.getState().streamStatuses.slow).toBeUndefined();

        useConnectionStore.setState({ connections: [] });
        await useBotStore.getState().fetchBots();
        expect(useBotStore.getState().connectionStatuses).toEqual({});
    });
});

describe('dashboard polling', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        getBots.mockReset();
        useBotStore.getState().stopPolling();
        useConnectionStore.setState({ connections: [connection('fast')] });
    });

    afterEach(() => {
        useBotStore.getState().stopPolling();
        vi.useRealTimers();
    });

    it('keeps the healthy cadence while another bot waits and a third backs off and recovers', async () => {
        const fast = connection('fast');
        const slow = connection('slow');
        const failing = connection('failing');
        useConnectionStore.setState({ connections: [fast, slow, failing] });
        const pending = deferred<BotsResponse>();
        const reads = new Map<string, number>();
        getBots.mockImplementation((conn: typeof fast) => {
            const count = (reads.get(conn.id) ?? 0) + 1;
            reads.set(conn.id, count);
            if (conn === slow) return pending.promise;
            if (conn === failing && count < 3) return Promise.reject(new Error('unavailable'));
            return Promise.resolve(response(conn.id));
        });

        useBotStore.getState().startPolling();
        await vi.advanceTimersByTimeAsync(0);
        await vi.advanceTimersByTimeAsync(5_000);
        expect(Object.fromEntries(reads)).toEqual({ fast: 2, slow: 1, failing: 1 });
        await vi.advanceTimersByTimeAsync(5_000);
        expect(Object.fromEntries(reads)).toEqual({ fast: 3, slow: 1, failing: 2 });

        useConnectionStore.getState().removeConnection(slow.id);
        pending.resolve(response('removed'));
        await vi.advanceTimersByTimeAsync(20_000);
        expect(Object.fromEntries(reads)).toEqual({ fast: 7, slow: 1, failing: 3 });
        expect(useBotStore.getState().bots.map(bot => bot.pair).sort()).toEqual(['failing', 'fast']);
        expect(useBotStore.getState().connectionStatuses.slow).toBeUndefined();

        await vi.advanceTimersByTimeAsync(5_000);
        expect(Object.fromEntries(reads)).toEqual({ fast: 8, slow: 1, failing: 4 });
    });

    it('이전 mount의 응답이 늦게 와도 polling 타이머를 중복 예약하지 않는다', async () => {
        const first = deferred<BotsResponse>();
        const second = deferred<BotsResponse>();
        getBots.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise).mockResolvedValue(response('FAST'));

        useBotStore.getState().startPolling();
        await vi.advanceTimersByTimeAsync(0);
        useBotStore.getState().stopPolling();
        useBotStore.getState().startPolling();
        await vi.advanceTimersByTimeAsync(0);
        expect(getBots).toHaveBeenCalledTimes(2);

        first.resolve(response('FAST'));
        second.resolve(response('FAST'));
        await Promise.all([first.promise, second.promise]);
        await vi.advanceTimersByTimeAsync(5_000);

        expect(getBots).toHaveBeenCalledTimes(3);
    });
});

describe('dashboard polling visibility', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        getBots.mockReset();
        getBots.mockResolvedValue(response('FAST'));
        useBotStore.getState().stopPolling();
        useConnectionStore.setState({ connections: [connection('fast')] });
    });

    afterEach(() => {
        useBotStore.getState().stopPolling();
        vi.useRealTimers();
    });

    it('숨긴 탭에서는 /bots를 부르지 않고 다시 보이면 즉시 1회 갱신한다', async () => {
        useBotStore.getState().startPolling();
        await vi.advanceTimersByTimeAsync(0);
        expect(getBots).toHaveBeenCalledTimes(1);

        setPageVisibility('hidden');
        await vi.advanceTimersByTimeAsync(120_000);
        expect(getBots).toHaveBeenCalledTimes(1);

        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(getBots).toHaveBeenCalledTimes(2);

        await vi.advanceTimersByTimeAsync(5_000);
        expect(getBots).toHaveBeenCalledTimes(3);
    });

    it('stopPolling 뒤에는 다시 보여도 호출하지 않고 타이머가 남지 않는다', async () => {
        useBotStore.getState().startPolling();
        await vi.advanceTimersByTimeAsync(0);
        useBotStore.getState().stopPolling();

        expect(vi.getTimerCount()).toBe(0);
        setPageVisibility('hidden');
        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(10_000);
        expect(getBots).toHaveBeenCalledTimes(1);
    });
});

describe('account reads', () => {
    const a = connection('account-a');
    const b = connection('account-b');
    const pair = 'BTC/USDT:USDT';
    const snapshots = new Map<string, ReturnType<typeof pendingSnapshot>>();

    function pendingSnapshot() {
        return { positions: deferred<Position[]>(), gridOrders: deferred<GridOrder[]>() };
    }

    function start(conn: typeof a, options?: { fresh: boolean }) {
        const pending = pendingSnapshot();
        snapshots.set(conn.id, pending);
        return { ...pending, done: useBotStore.getState().fetchGlobalData(conn.id, options) };
    }

    function values(n: number) {
        const positions: Position[] = [{
            pair, side: 'LONG', amount: n, entry_price: 100, current_price: 100,
            unrealized_pnl: 0, unrealized_pnl_pct: 0, leverage: 1, entry_time: '',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }];
        const gridOrders: GridOrder[] = [{ pair, side: 'LONG', level: 1, amount: n, price: 100, order_id: `order-${n}`, is_active: true }];
        return { positions, gridOrders };
    }

    function finish(read: ReturnType<typeof start>, snapshot: ReturnType<typeof values>) {
        read.positions.resolve(snapshot.positions);
        read.gridOrders.resolve(snapshot.gridOrders);
        return read.done;
    }

    beforeEach(() => {
        snapshots.clear();
        useConnectionStore.setState({ connections: [a, b] });
        useBotStore.setState({ accountData: new Map() });
        getAllPositions.mockReset().mockImplementation((conn: typeof a) => snapshots.get(conn.id)!.positions.promise);
        getAllGridOrders.mockReset().mockImplementation((conn: typeof a) => snapshots.get(conn.id)!.gridOrders.promise);
    });

    it('keeps a late A response separate from the newer B snapshot for the same pair', async () => {
        const first = start(a);
        const second = start(b);
        await finish(second, values(2));
        await finish(first, values(1));

        const { accountData } = useBotStore.getState();
        expect(accountData.get(a)).toMatchObject(values(1));
        expect(accountData.get(b)).toMatchObject(values(2));
    });

    it('publishes positions independently when B grid orders fail and keeps only B’s last successful grid', async () => {
        await finish(start(a), values(1));
        const read = start(b);
        read.positions.resolve(values(2).positions);
        await read.positions.promise;
        expect(useBotStore.getState().accountData.get(b)).toMatchObject({
            positions: values(2).positions, queries: { gridOrders: { pending: true } },
        });
        read.gridOrders.reject(new Error('grid unavailable'));
        await read.done;
        expect(useBotStore.getState().accountData.get(b)).toMatchObject({
            positions: values(2).positions, queries: { gridOrders: { pending: false, error: 'grid unavailable' } },
        });
        expect(useBotStore.getState().accountData.get(b)?.gridOrders).toBeUndefined();

        await finish(start(b), values(3));
        const lastSuccess = useBotStore.getState().accountData.get(b)?.queries?.gridOrders?.lastSuccess;
        expect(lastSuccess).toBeDefined();
        const retry = start(b);
        retry.positions.resolve(values(4).positions);
        retry.gridOrders.reject(new Error('grid unavailable'));
        await retry.done;

        expect(useBotStore.getState().accountData.get(b)).toMatchObject({
            ...values(3), positions: values(4).positions,
            queries: { gridOrders: { error: 'grid unavailable', lastSuccess } },
        });
        expect(useBotStore.getState().accountData.get(a)).toMatchObject(values(1));
    });

    it('keeps the latest read when a pre-command read for the same connection finishes last', async () => {
        const first = start(a);
        const second = start(a, { fresh: true });
        await finish(second, values(2));
        await finish(first, values(1));

        expect(useBotStore.getState().accountData.get(a)).toMatchObject(values(2));
    });

    it('discards the snapshot and pending read when the same ID is pointed at a different bot', async () => {
        await finish(start(a), values(1));
        const pending = start(a);
        const replacement = { ...a, url: 'http://replacement' };
        useConnectionStore.setState({ connections: [replacement, b] });
        expect(useBotStore.getState().accountData.has(a)).toBe(false);
        await finish(start(replacement), values(3));
        await finish(pending, values(2));

        expect([...useBotStore.getState().accountData]).toMatchObject([[replacement, values(3)]]);
    });
});

describe('reads after a command', () => {
    beforeEach(() => {
        getBots.mockReset();
        getAllPositions.mockReset().mockResolvedValue([]);
        getAllGridOrders.mockReset().mockResolvedValue([]);
        closeAllPositions.mockReset().mockResolvedValue(undefined);
        useConnectionStore.setState({ connections: [connection('fast')] });
    });

    it('poll의 읽기는 진행 중인 요청을 공유하고, 명령 뒤의 읽기는 새 요청을 시작한다', async () => {
        // 명령 전에 시작한 요청의 응답은 명령 전 상태다. 그것을 받으면 화면이 다음 poll까지 낡는다.
        await useBotStore.getState().fetchGlobalData('fast');
        expect(getAllPositions).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: false });
        expect(getAllGridOrders).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: false });

        await useBotStore.getState().closeAllPositions('fast');
        expect(getAllPositions).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: true });
        expect(getAllGridOrders).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: true });
    });

    it('목록 읽기도 poll은 공유하고 명령 뒤에만 새로 읽는다', async () => {
        getBots.mockResolvedValue(response('FAST'));

        await useBotStore.getState().fetchBots();
        expect(getBots).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: false });

        await useBotStore.getState().fetchBots({ fresh: true });
        expect(getBots).toHaveBeenLastCalledWith(expect.anything(), undefined, { fresh: true });
    });
});

describe('selectBot', () => {
    beforeEach(() => {
        getBotDetail.mockReset();
        getCandles.mockReset();
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false });
    });

    it('shows the selected bot as soon as detail arrives while candles are still loading', async () => {
        const pendingCandles = deferred<import('../types').Candle[]>();
        const detail = { status: { pair: 'BTC/USDT:USDT', config_name: 'breakout' } } as import('../types').BotDetail;
        getBotDetail.mockResolvedValue(detail);
        getCandles.mockReturnValue(pendingCandles.promise);

        const selected = useBotStore.getState().selectBot('fast', 'BTC/USDT:USDT', 'breakout');
        await vi.waitFor(() => expect(useBotStore.getState().selectedBotDetail).toBe(detail));
        expect(useBotStore.getState().isLoading).toBe(false);
        expect(useBotStore.getState().selectedBotCandles).toEqual([]);

        const candles = [{ time: 1, open: 1, high: 1, low: 1, close: 1, volume: 1 }] as import('../types').Candle[];
        pendingCandles.resolve(candles);
        await selected;
        expect(useBotStore.getState().selectedBotCandles).toBe(candles);
    });

    it('draws a new selection from a short first window rather than the whole opening one', async () => {
        getBotDetail.mockResolvedValue({ status: { pair: 'BTC/USDT:USDT', config_name: 'breakout' } });
        getCandles.mockResolvedValue([]);

        await useBotStore.getState().selectBot('fast', 'ETH/USDT:USDT', 'breakout');

        // [connection, pair, limit, since, ...]: 300 bars to draw from, and no `since`.
        expect(getCandles.mock.calls.at(-1)?.slice(1, 4)).toEqual(['ETH/USDT:USDT', 300, 0]);
    });

    it('does not start another full candle request during the initial selection', async () => {
        const pendingCandles = deferred<import('../types').Candle[]>();
        getBotDetail.mockResolvedValue({ status: { pair: 'BTC/USDT:USDT', config_name: 'breakout' } });
        getCandles.mockReturnValue(pendingCandles.promise);

        const selected = useBotStore.getState().selectBot('fast', 'BTC/USDT:USDT', 'breakout');
        await vi.waitFor(() => expect(useBotStore.getState().selectedBotDetail).not.toBeNull());
        await useBotStore.getState().refreshBot('fast', 'BTC/USDT:USDT', 'breakout');
        expect(getCandles).toHaveBeenCalledTimes(1);

        pendingCandles.resolve([]);
        await selected;
    });

    it('publishes a late detail success after the candle request fails and recovers candles independently', async () => {
        const pendingDetail = deferred<import('../types').BotDetail>();
        getBotDetail.mockReturnValue(pendingDetail.promise);
        getCandles.mockRejectedValueOnce(new Error('candle unavailable'));
        const store = useBotStore.getState();
        const selecting = store.selectBot('fast', 'BTC/USDT:USDT', 'breakout');
        await vi.waitFor(() => expect(useBotStore.getState().candleQuery?.error).toBe('candle unavailable'));

        const detail = { status: { pair: 'BTC/USDT:USDT', config_name: 'breakout' } } as import('../types').BotDetail;
        pendingDetail.resolve(detail);
        await selecting;

        expect(useBotStore.getState().selectedBotDetail).toBe(detail);
        expect(useBotStore.getState().detailQuery?.lastSuccess).toBeDefined();
        expect(useBotStore.getState().connectionStatuses.fast?.status).not.toBe('error');

        const candle = { time: 1, open: 1, high: 1, low: 1, close: 1, volume: 1 };
        getBotDetail.mockRejectedValueOnce(new Error('detail unavailable'));
        getCandles.mockResolvedValueOnce([candle]);
        await store.refreshBot('fast', 'BTC/USDT:USDT', 'breakout');
        expect(useBotStore.getState().selectedBotCandles).toEqual([candle]);
        expect(useBotStore.getState().candleQuery?.error).toBeUndefined();
        expect(useBotStore.getState().detailQuery).toMatchObject({ error: 'detail unavailable', lastSuccess: expect.any(Number) });
        expect(useBotStore.getState().selectedBotDetail).toBe(detail);
    });
});


describe('화면을 유지하는 갱신', () => {
    type Detail = import('../types').BotDetail;
    type Candle = import('../types').Candle;
    const PAIR = 'BTC/USDT:USDT';
    const detail = (configName: string, tag = 'first') => ({ status: { pair: PAIR, config_name: configName }, tag }) as unknown as Detail;
    const candle = (time: number) => ({ time, open: 1, high: 1, low: 1, close: 1, volume: 1 }) as Candle;

    /** Loads the screen the way BotDetail does, so the store holds a detail and candles. */
    async function openScreen(configName = 'alpha') {
        getBotDetail.mockResolvedValue(detail(configName));
        getCandles.mockResolvedValue([candle(100), candle(200)]);
        await useBotStore.getState().selectBot('fast', PAIR, configName);
        getBotDetail.mockClear();
        getCandles.mockClear();
    }

    beforeEach(() => {
        getBotDetail.mockReset();
        getCandles.mockReset();
        getAllPositions.mockReset().mockResolvedValue([]);
        getAllGridOrders.mockReset().mockResolvedValue([]);
        controlBot.mockReset().mockResolvedValue(undefined);
        closeAllPositions.mockReset().mockResolvedValue(undefined);
        manualEntry.mockReset().mockResolvedValue(undefined);
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.getState().cancelInflight();
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false, commands: {} });
    });

    /** Every value `selectedBotDetail` takes while `run` is going. */
    async function watchDetail(run: () => Promise<unknown>) {
        const seen: Array<Detail | null> = [];
        const stop = useBotStore.subscribe(state => { seen.push(state.selectedBotDetail); });
        try { await run(); } finally { stop(); }
        return seen;
    }

    it('같은 선택으로 다시 들어오면 화면을 비우지 않고 뒤에서 갱신한다', async () => {
        await openScreen('alpha');
        const before = useBotStore.getState().selectedBotDetail;
        getBotDetail.mockResolvedValue(detail('alpha', 'second'));
        getCandles.mockResolvedValue([]);

        const seen = await watchDetail(() => useBotStore.getState().selectBot('fast', PAIR, 'alpha'));

        expect(before).not.toBeNull();
        expect(seen.every(value => value !== null)).toBe(true);
        expect(useBotStore.getState().isLoading).toBe(false);
        expect((useBotStore.getState().selectedBotDetail as unknown as { tag: string }).tag).toBe('second');
        // 처음 선택이 아니므로 전체 캔들이 아니라 새 봉만 받는다.
        expect(getCandles).toHaveBeenCalledTimes(1);
        expect(getCandles.mock.calls[0][3]).toBe(200);
    });

    it('다른 선택이면 비우고 처음부터 읽는다', async () => {
        await openScreen('alpha');
        getBotDetail.mockResolvedValue(detail('beta'));
        getCandles.mockResolvedValue([candle(300)]);

        const seen = await watchDetail(() => useBotStore.getState().selectBot('fast', PAIR, 'beta'));

        expect(seen[0]).toBeNull();
        expect(useBotStore.getState().selectedBotDetail?.status.config_name).toBe('beta');
        expect(getCandles.mock.calls[0][3]).toBe(0);
    });

    it('keeps B detail when a command on A finishes after switching to B with the same pair and config', async () => {
        const other = connection('other');
        useConnectionStore.setState(state => ({ connections: [...state.connections, other] }));
        await openScreen('alpha');

        const command = deferred<void>();
        controlBot.mockReturnValueOnce(command.promise);
        const closing = useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        const detailB = detail('alpha', 'from-b');
        getBotDetail.mockImplementation((conn: { id: string }) =>
            Promise.resolve(conn.id === other.id ? detailB : detail('alpha', 'from-a')));
        await useBotStore.getState().selectBot(other.id, PAIR, 'alpha');

        command.resolve();
        await closing;

        expect(useBotStore.getState().selectedBotDetail).toBe(detailB);
    });

    it('다른 전략이 가진 포지션을 close해도 화면이 비지 않고 화면 config 그대로 갱신한다', async () => {
        await openScreen('alpha');
        getBotDetail.mockResolvedValue(detail('alpha', 'after-close'));
        getCandles.mockResolvedValue([]);

        const seen = await watchDetail(() => useBotStore.getState().closePosition('fast', PAIR, 'beta'));

        expect(controlBot).toHaveBeenCalledWith(expect.anything(), PAIR, 'close_position', 'beta');
        expect(seen.every(value => value !== null)).toBe(true);
        // 포지션 주인(beta)이 아니라 화면(alpha)을 읽는다. 존재하지 않는 화면을 요청하지 않는다.
        expect(getBotDetail.mock.calls.map(call => call[3])).toEqual(['alpha']);
        expect(useBotStore.getState().selectedBotDetail?.status.config_name).toBe('alpha');
        expect(useBotStore.getState().isLoading).toBe(false);
        expect(getCandles.mock.calls.every(call => call[3] === 200)).toBe(true);
    });

    it('진행 중인 갱신과 겹친 명령 뒤 갱신은 버려지지 않고 그 갱신 뒤에 한 번 실행된다', async () => {
        await openScreen('alpha');
        const inFlight = deferred<Detail>();
        getBotDetail.mockReturnValueOnce(inFlight.promise).mockResolvedValue(detail('alpha', 'after-command'));
        getCandles.mockResolvedValue([]);

        const poll = useBotStore.getState().refreshBot('fast', PAIR, 'alpha');
        await vi.waitFor(() => expect(getBotDetail).toHaveBeenCalledTimes(1));
        const afterCommand = useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        await vi.waitFor(() => expect(controlBot).toHaveBeenCalled());
        await Promise.resolve();
        expect(getBotDetail).toHaveBeenCalledTimes(1);

        inFlight.resolve(detail('alpha', 'before-command'));
        await Promise.all([poll, afterCommand]);

        expect(getBotDetail).toHaveBeenCalledTimes(2);
        expect((useBotStore.getState().selectedBotDetail as unknown as { tag: string }).tag).toBe('after-command');
    });

    it('진행 중인 refresh가 그 사이 스크롤로 붙은 과거 봉을 지우지 않는다(C6-R F-M1)', async () => {
        await openScreen('alpha');
        const pendingRefreshCandles = deferred<Candle[]>();
        getBotDetail.mockResolvedValue(detail('alpha', 'refreshed'));
        getCandles.mockReturnValueOnce(pendingRefreshCandles.promise);

        const poll = useBotStore.getState().refreshBot('fast', PAIR, 'alpha');
        await vi.waitFor(() => expect(getCandles).toHaveBeenCalledTimes(1));

        getCandlesPeriod.mockResolvedValue({ candles: [candle(50), candle(75)], truncated: false });
        const added = await useBotStore.getState().fetchOlderCandles(
            'fast', PAIR, 'alpha', 0, 100, new AbortController().signal,
        );
        expect(added).toBe(true);
        expect(useBotStore.getState().selectedBotCandles.map(c => c.time)).toEqual([50, 75, 100, 200]);

        pendingRefreshCandles.resolve([]);
        await poll;

        expect(useBotStore.getState().selectedBotCandles.map(c => c.time)).toEqual([50, 75, 100, 200]);
    });

    it('겹친 요청이 여럿이어도 뒤에서 한 번만 다시 읽는다', async () => {
        await openScreen('alpha');
        const inFlight = deferred<Detail>();
        getBotDetail.mockReturnValueOnce(inFlight.promise).mockResolvedValue(detail('alpha', 'latest'));
        getCandles.mockResolvedValue([]);

        const first = useBotStore.getState().refreshBot('fast', PAIR, 'alpha');
        await vi.waitFor(() => expect(getBotDetail).toHaveBeenCalledTimes(1));
        const rest = [1, 2, 3].map(() => useBotStore.getState().refreshBot('fast', PAIR, 'alpha'));
        inFlight.resolve(detail('alpha', 'stale'));
        await Promise.all([first, ...rest]);

        expect(getBotDetail).toHaveBeenCalledTimes(2);
    });

    it('cancelInflight는 기다리던 갱신을 취소하고, 선택 로딩 중이면 isLoading을 내린다', async () => {
        const pendingDetail = deferred<Detail>();
        getBotDetail.mockReturnValue(pendingDetail.promise);
        getCandles.mockResolvedValue([]);

        const selecting = useBotStore.getState().selectBot('fast', PAIR, 'alpha');
        expect(useBotStore.getState().isLoading).toBe(true);
        useBotStore.getState().cancelInflight();
        pendingDetail.reject(Object.assign(new Error('canceled'), { code: 'ERR_CANCELED' }));
        await selecting;

        expect(useBotStore.getState().isLoading).toBe(false);
        expect(useBotStore.getState().detailQuery?.error).toBeUndefined();
    });

    it('새 선택이 이전 선택을 취소해도 isLoading은 새 선택이 쥔다', async () => {
        const first = deferred<Detail>();
        getBotDetail.mockReturnValueOnce(first.promise).mockReturnValue(new Promise(() => {}));
        getCandles.mockResolvedValue([]);

        const firstSelect = useBotStore.getState().selectBot('fast', PAIR, 'alpha');
        void useBotStore.getState().selectBot('fast', PAIR, 'beta');
        first.reject(Object.assign(new Error('canceled'), { code: 'ERR_CANCELED' }));
        await firstSelect;

        expect(useBotStore.getState().isLoading).toBe(true);
    });

    it('Close All 뒤에도 화면 상세를 갱신한다', async () => {
        await openScreen('alpha');
        getBotDetail.mockResolvedValue(detail('alpha', 'after-close-all'));
        getCandles.mockResolvedValue([]);

        await useBotStore.getState().closeAllPositions('fast');

        expect(getBotDetail).toHaveBeenCalledTimes(1);
        expect((useBotStore.getState().selectedBotDetail as unknown as { tag: string }).tag).toBe('after-close-all');
    });
});

describe('명령의 진행과 실패', () => {
    const PAIR = 'BTC/USDT:USDT';
    const key = 'close:BTC/USDT:USDT:alpha';

    beforeEach(() => {
        vi.useFakeTimers();
        getBotDetail.mockReset();
        getCandles.mockReset();
        getAllPositions.mockReset().mockResolvedValue([]);
        getAllGridOrders.mockReset().mockResolvedValue([]);
        controlBot.mockReset();
        manualEntry.mockReset();
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false, commands: {} });
    });

    afterEach(() => { vi.useRealTimers(); });

    it('진행 중에는 pending이고 같은 명령을 다시 보내지 않으며 끝나면 지운다', async () => {
        const command = deferred<void>();
        controlBot.mockReturnValue(command.promise);

        const first = useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        expect(useBotStore.getState().commands[key]).toEqual({ status: 'pending' });
        await useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        expect(controlBot).toHaveBeenCalledTimes(1);
        // 다른 행의 명령은 막지 않는다.
        expect(useBotStore.getState().commands['close:BTC/USDT:USDT:beta']).toBeUndefined();

        command.resolve();
        await first;
        expect(useBotStore.getState().commands[key]).toBeUndefined();
    });

    it('실패하면 서버가 준 사유를 그 명령에 남기고, 전역 오류 배너는 건드리지 않으며, 시간이 지나면 지운다', async () => {
        controlBot.mockRejectedValue(Object.assign(new Error('Request failed with status code 409'), {
            isAxiosError: true,
            response: { status: 409, data: { detail: 'Position already closed' } },
        }));

        await useBotStore.getState().closePosition('fast', PAIR, 'alpha');

        expect(useBotStore.getState().commands[key]).toEqual({ status: 'failed', message: 'Position already closed' });
        expect(useBotStore.getState().detailQuery?.error).toBeUndefined();

        await vi.advanceTimersByTimeAsync(10_000);
        expect(useBotStore.getState().commands[key]).toBeUndefined();
    });

    it('실패한 명령은 다시 시도할 수 있고, 성공하면 실패 표시가 사라진다', async () => {
        controlBot.mockRejectedValueOnce(new Error('boom')).mockResolvedValue(undefined);

        await useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        expect(useBotStore.getState().commands[key]?.status).toBe('failed');

        await useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        expect(controlBot).toHaveBeenCalledTimes(2);
        expect(useBotStore.getState().commands[key]).toBeUndefined();
    });

    it('수동 주문은 성공 여부를 돌려주고, 실패 사유는 manual 명령에 남는다', async () => {
        manualEntry.mockRejectedValueOnce(new Error('insufficient margin')).mockResolvedValue(undefined);

        expect(await useBotStore.getState().manualEntry('fast', PAIR, 'long', 10, 2)).toBe(false);
        expect(useBotStore.getState().commands.manual).toEqual({ status: 'failed', message: 'insufficient margin' });

        expect(await useBotStore.getState().manualEntry('fast', PAIR, 'long', 10, 2)).toBe(true);
        expect(useBotStore.getState().commands.manual).toBeUndefined();
    });

    it('명령은 화면 갱신까지 끝나야 끝난다', async () => {
        controlBot.mockResolvedValue(undefined);
        const positions = deferred<never[]>();
        getAllPositions.mockReturnValue(positions.promise);

        const closing = useBotStore.getState().closePosition('fast', PAIR, 'alpha');
        await vi.advanceTimersByTimeAsync(0);
        expect(useBotStore.getState().commands[key]).toEqual({ status: 'pending' });

        positions.resolve([]);
        await closing;
        expect(useBotStore.getState().commands[key]).toBeUndefined();
    });
});


describe('캔들 읽기', () => {
    type Candle = import('../types').Candle;
    type Detail = import('../types').BotDetail;
    const PAIR = 'BTC/USDT:USDT';
    const bar = (time: number, close = 1) => ({ time, open: close, high: close, low: close, close, volume: 1 }) as Candle;
    const detail = (configName: string) => ({ status: { pair: PAIR, config_name: configName } }) as unknown as Detail;

    beforeEach(() => {
        getBotDetail.mockReset().mockImplementation((_c: unknown, _p: string, _s: unknown, config: string) => Promise.resolve(detail(config)));
        getCandles.mockReset();
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.getState().cancelInflight();
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false, commands: {} });
    });

    it('첫 로드는 전체 창(limit=0)이 아니라 정해진 봉 수만 요청한다', async () => {
        getCandles.mockResolvedValue([bar(100)]);

        await useBotStore.getState().selectBot('fast', PAIR, 'first-load');

        const [, , limit, since] = getCandles.mock.calls[0];
        expect(limit).toBeGreaterThan(0);
        expect(limit).toBeLessThanOrEqual(1000);
        expect(since).toBe(0);
    });

    it('이후 갱신은 마지막 봉부터 받아 붙이고, 달라진 게 없으면 배열을 바꾸지 않는다', async () => {
        getCandles.mockResolvedValueOnce([bar(100), bar(200)]);
        await useBotStore.getState().selectBot('fast', PAIR, 'poll');
        const first = useBotStore.getState().selectedBotCandles;

        getCandles.mockResolvedValueOnce([bar(200)]);
        await useBotStore.getState().refreshBot('fast', PAIR, 'poll');
        expect(getCandles.mock.calls[1][3]).toBe(200);
        expect(useBotStore.getState().selectedBotCandles).toBe(first);

        getCandles.mockResolvedValueOnce([bar(200), bar(300)]);
        await useBotStore.getState().refreshBot('fast', PAIR, 'poll');
        expect(useBotStore.getState().selectedBotCandles.map(c => c.time)).toEqual([100, 200, 300]);
        expect(useBotStore.getState().selectedBotCandles[0]).toBe(first[0]);
    });

    it('다른 화면을 보고 돌아오면 전체 창을 다시 받지 않고 그 뒤 봉만 받는다', async () => {
        getCandles.mockResolvedValueOnce([bar(100), bar(200)]);
        await useBotStore.getState().selectBot('fast', PAIR, 'cache-a');
        getCandles.mockResolvedValueOnce([bar(900)]);
        await useBotStore.getState().selectBot('fast', PAIR, 'cache-b');

        getCandles.mockResolvedValueOnce([bar(200), bar(300)]);
        await useBotStore.getState().selectBot('fast', PAIR, 'cache-a');

        const [, , , since] = getCandles.mock.calls[2];
        expect(since).toBe(200);
        expect(useBotStore.getState().selectedBotCandles.map(c => c.time)).toEqual([100, 200, 300]);
    });

    it('오래 떠나 있던 화면의 캐시는 쓰지 않는다(빈 구간을 만들지 않는다)', async () => {
        vi.useFakeTimers();
        try {
            getCandles.mockResolvedValueOnce([bar(100), bar(200)]);
            await useBotStore.getState().selectBot('fast', PAIR, 'stale-a');
            getCandles.mockResolvedValueOnce([bar(900)]);
            await useBotStore.getState().selectBot('fast', PAIR, 'stale-b');
            vi.advanceTimersByTime(11 * 60 * 1000);

            getCandles.mockResolvedValueOnce([bar(100), bar(200), bar(300)]);
            await useBotStore.getState().selectBot('fast', PAIR, 'stale-a');

            expect(getCandles.mock.calls[2][3]).toBe(0);
        } finally {
            vi.useRealTimers();
        }
    });
});

describe('fetchOlderCandles', () => {
    type Candle = import('../types').Candle;
    const PAIR = 'BTC/USDT:USDT';
    const bar = (time: number, close = 1) => ({ time, open: close, high: close, low: close, close, volume: 1 }) as Candle;

    beforeEach(() => {
        getBotDetail.mockReset();
        getCandles.mockReset();
        getCandlesPeriod.mockReset();
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false });
    });

    async function select(config: string, candles: Candle[]) {
        getBotDetail.mockResolvedValue({ status: { pair: PAIR, config_name: config } });
        getCandles.mockResolvedValueOnce(candles);
        await useBotStore.getState().selectBot('fast', PAIR, config);
    }

    it('과거 봉을 앞에 붙이고 추가됐음을 알린다', async () => {
        await select('a', [bar(100), bar(200)]);
        getCandlesPeriod.mockResolvedValue({ candles: [bar(50), bar(75)], truncated: false });
        const controller = new AbortController();

        const added = await useBotStore.getState().fetchOlderCandles('fast', PAIR, 'a', 0, 100, controller.signal);

        expect(added).toBe(true);
        expect(useBotStore.getState().selectedBotCandles.map(c => c.time)).toEqual([50, 75, 100, 200]);
        expect(getCandlesPeriod).toHaveBeenCalledWith(
            expect.objectContaining({ id: 'fast' }), PAIR, 0, 100, 'a', controller.signal,
        );
    });

    it('빈 응답이면 추가 없음을 알리고 배열을 바꾸지 않는다', async () => {
        await select('a', [bar(100), bar(200)]);
        const held = useBotStore.getState().selectedBotCandles;
        getCandlesPeriod.mockResolvedValue({ candles: [], truncated: false });

        const added = await useBotStore.getState().fetchOlderCandles('fast', PAIR, 'a', 0, 100, new AbortController().signal);

        expect(added).toBe(false);
        expect(useBotStore.getState().selectedBotCandles).toBe(held);
    });

    it('구버전 서버가 기간을 무시한 응답(이미 가진 것과 겹침만)은 추가 없음으로 본다', async () => {
        await select('a', [bar(100), bar(200)]);
        const held = useBotStore.getState().selectedBotCandles;
        getCandlesPeriod.mockResolvedValue({ candles: [bar(100), bar(200)], truncated: false });

        const added = await useBotStore.getState().fetchOlderCandles('fast', PAIR, 'a', 0, 100, new AbortController().signal);

        expect(added).toBe(false);
        expect(useBotStore.getState().selectedBotCandles).toBe(held);
    });

    it('취소된 요청은 늦게 와도 붙이지 않는다', async () => {
        await select('a', [bar(100), bar(200)]);
        const held = useBotStore.getState().selectedBotCandles;
        const controller = new AbortController();
        const pending = deferred<{ candles: Candle[]; truncated: boolean }>();
        getCandlesPeriod.mockReturnValue(pending.promise);

        const call = useBotStore.getState().fetchOlderCandles('fast', PAIR, 'a', 0, 100, controller.signal);
        controller.abort();
        pending.resolve({ candles: [bar(50)], truncated: false });
        const added = await call;

        expect(added).toBe(false);
        expect(useBotStore.getState().selectedBotCandles).toBe(held);
    });

    it('응답이 오기 전에 다른 선택으로 바뀌면 그 선택에는 붙이지 않는다', async () => {
        await select('a', [bar(100), bar(200)]);
        const pending = deferred<{ candles: Candle[]; truncated: boolean }>();
        getCandlesPeriod.mockReturnValue(pending.promise);
        const call = useBotStore.getState().fetchOlderCandles('fast', PAIR, 'a', 0, 100, new AbortController().signal);

        await select('b', [bar(500)]);
        const heldB = useBotStore.getState().selectedBotCandles;
        pending.resolve({ candles: [bar(50)], truncated: false });
        const added = await call;

        expect(added).toBe(false);
        expect(useBotStore.getState().selectedBotCandles).toBe(heldB);
    });
});
