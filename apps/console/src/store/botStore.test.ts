import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { BotsResponse } from '../types';

const getBots = vi.fn();
vi.mock('../services/api', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../services/api')>()),
    getBots: (...args: unknown[]) => getBots(...args),
    getCandles: vi.fn(),
    getBotDetail: vi.fn(),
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
