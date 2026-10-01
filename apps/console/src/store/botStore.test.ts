import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BotsResponse } from '../types';

const getBots = vi.fn();
const getBotDetail = vi.fn();
const getCandles = vi.fn();
vi.mock('../services/api', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../services/api')>()),
    getBots: (...args: unknown[]) => getBots(...args),
    getCandles: (...args: unknown[]) => getCandles(...args),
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

describe('selectBot', () => {
    beforeEach(() => {
        getBotDetail.mockReset();
        getCandles.mockReset();
        useConnectionStore.setState({ connections: [connection('fast')] });
        useBotStore.setState({ selectedBotDetail: null, selectedBotCandles: [], isLoading: false, error: null });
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

    it('ignores a late detail response when the candle request has failed', async () => {
        const pendingDetail = deferred<import('../types').BotDetail>();
        getBotDetail.mockReturnValue(pendingDetail.promise);
        getCandles.mockRejectedValue(new Error('candle unavailable'));

        await useBotStore.getState().selectBot('fast', 'BTC/USDT:USDT', 'breakout');
        pendingDetail.resolve({ status: { pair: 'BTC/USDT:USDT', config_name: 'breakout' } } as import('../types').BotDetail);
        await pendingDetail.promise;
        await Promise.resolve();

        expect(useBotStore.getState().selectedBotDetail).toBeNull();
        expect(useBotStore.getState().error).toBe('candle unavailable');
    });
});
