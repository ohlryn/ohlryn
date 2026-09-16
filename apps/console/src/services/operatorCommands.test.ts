import { beforeEach, expect, it, vi } from 'vitest';
import axios from 'axios';
import { sendOperatorCommand } from './operatorCommands';

beforeEach(() => { sessionStorage.clear(); });
const connection = { id: 'binance', url: 'http://localhost:18010', username: 'operator' };

it('keeps the same request identity after a response is lost', async () => {
    const payloads: Record<string, unknown>[] = [];
    const api = axios.create({ adapter: async config => {
        const payload = JSON.parse(config.data);
        payloads.push(payload);
        if (payloads.length === 1) throw new Error('response lost');
        return { config, headers: {}, status: 200, statusText: 'OK', data: {
            request_id: payload.request_id, action: payload.action, status: 'completed', result: { paused: true, outcomes: [] }, error: null,
        } };
    } });
    await expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('response lost');
    await expect(sendOperatorCommand(api, connection, { action: 'stop' })).resolves.toMatchObject({ status: 'completed' });
    expect(payloads[0].request_id).toBe(payloads[1].request_id);
});

it('waits for the runner instead of treating queue admission as execution', async () => {
    vi.useFakeTimers();
    try {
        const calls: string[] = [];
        const api = axios.create({ adapter: async config => {
            calls.push(config.method!);
            return { config, headers: {}, status: 200, statusText: 'OK', data: {
                request_id: config.method === 'post' ? JSON.parse(config.data).request_id : config.url!.split('/').at(-1),
                action: 'stop', status: config.method === 'post' ? 'queued' : 'completed', result: { paused: true, outcomes: [] }, error: null,
            } };
        } });
        const result = sendOperatorCommand(api, connection, { action: 'stop' });
        await vi.advanceTimersByTimeAsync(1000);
        expect(await result).toMatchObject({ status: 'completed' });
        expect(calls).toEqual(['post', 'get']);
    } finally { vi.useRealTimers(); }
});

it('coalesces simultaneous clicks into one request', async () => {
    const payloads: string[] = [];
    const api = axios.create({ adapter: async config => {
        payloads.push(config.data);
        const body = JSON.parse(config.data);
        return { config, headers: {}, status: 200, statusText: 'OK', data: { ...body, status: 'completed', result: { paused: true, outcomes: [] }, error: null } };
    } });
    await Promise.all([sendOperatorCommand(api, connection, { action: 'stop' }), sendOperatorCommand(api, connection, { action: 'stop' })]);
    expect(payloads).toHaveLength(1);
});

it('retains uncertain requests across module reloads', async () => {
    const identities: string[] = [];
    const api = axios.create({ adapter: async config => {
        const body = JSON.parse(config.data);
        identities.push(body.request_id);
        return { config, headers: {}, status: 200, statusText: 'OK', data: { ...body, status: 'uncertain', result: null, error: null } };
    } });
    await expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('uncertain');
    vi.resetModules();
    const reloaded = await import('./operatorCommands');
    await expect(reloaded.sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('uncertain');
    expect(identities[0]).toBe(identities[1]);
});

it.each([
    { result: null, expected: 'Invalid command result' },
    { result: { paused: true, outcomes: [{ status: 'rejected' }] }, expected: 'Some commands' },
])('retains requests whose completed result cannot confirm success: $expected', async ({ result, expected }) => {
    const identities: string[] = [];
    const api = axios.create({ adapter: async config => {
        const body = JSON.parse(config.data);
        identities.push(body.request_id);
        return { config, headers: {}, status: 200, statusText: 'OK', data: { ...body, status: 'completed', result, error: null } };
    } });
    await expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow(expected);
    await expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow(expected);
    expect(identities[0]).toBe(identities[1]);
});

it('permits a new identity after a definitive rejection', async () => {
    const identities: string[] = [];
    const api = axios.create({ adapter: async config => {
        const body = JSON.parse(config.data);
        identities.push(body.request_id);
        return { config, headers: {}, status: 200, statusText: 'OK', data: { ...body, status: 'rejected', result: null, error: { code: 'safety', message: 'Entry halted' } } };
    } });
    await expect(sendOperatorCommand(api, connection, { action: 'manual_entry', side: 'long' })).rejects.toThrow('Entry halted');
    await expect(sendOperatorCommand(api, connection, { action: 'manual_entry', side: 'long' })).rejects.toThrow('Entry halted');
    expect(identities[0]).not.toBe(identities[1]);
});

it('releases a resolved leverage request only for the next explicit click', async () => {
    const identities: string[] = [];
    const api = axios.create({ adapter: async config => {
        const body = JSON.parse(config.data);
        identities.push(body.request_id);
        const resolution = identities.length === 2 ? {
            retry_allowed: true, resolving_request_id: 'resolved-fixture', resolved_at: '2026-09-13T00:00:00Z',
            kind: 'leverage_binding_confirmed_no_order_submission',
        } : undefined;
        return { config, headers: {}, status: 200, statusText: 'OK', data: {
            ...body, status: identities.length < 3 ? 'uncertain' : 'completed', result: { outcomes: [], resolution }, error: null,
        } };
    } });
    const command = { action: 'manual_entry' as const, side: 'long' as const, leverage: 5 };
    await expect(sendOperatorCommand(api, connection, command)).rejects.toThrow('uncertain');
    await expect(sendOperatorCommand(api, connection, command)).rejects.toThrow('No order was submitted');
    expect(identities).toHaveLength(2); // Recovery never automatically submits another order.
    expect(identities[0]).toBe(identities[1]);
    await expect(sendOperatorCommand(api, connection, command)).resolves.toMatchObject({ status: 'completed' });
    expect(identities[2]).not.toBe(identities[0]);
});

it.each(['stop', 'manual_entry'] as const)('retains %s when resolution does not prove no order submission', async action => {
    const identities: string[] = [];
    const api = axios.create({ adapter: async config => {
        const body = JSON.parse(config.data);
        identities.push(body.request_id);
        return { config, headers: {}, status: 200, statusText: 'OK', data: {
            ...body, status: 'uncertain', error: null, result: { outcomes: [], resolution: {
                retry_allowed: true, kind: action === 'stop' ? 'leverage_binding_confirmed_no_order_submission' : 'unknown',
                resolving_request_id: 'resolved-fixture', resolved_at: '2026-09-13T00:00:00Z',
            } },
        } };
    } });
    await expect(sendOperatorCommand(api, connection, { action })).rejects.toThrow('uncertain');
    await expect(sendOperatorCommand(api, connection, { action })).rejects.toThrow('uncertain');
    expect(identities[0]).toBe(identities[1]);
});

it('does not submit when it cannot save the request identity', async () => {
    const transport = vi.fn();
    const api = axios.create({ adapter: transport });
    const blocked = vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => { throw new Error('storage blocked'); });
    try {
        await expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('storage blocked');
        expect(transport).not.toHaveBeenCalled();
    } finally { blocked.mockRestore(); }
});

it('retains a pending identity after polling times out', async () => {
    vi.useFakeTimers();
    try {
        const identities: string[] = [];
        const api = axios.create({ adapter: async config => {
            const requestId = config.method === 'post' ? JSON.parse(config.data).request_id : config.url!.split('/').at(-1);
            if (config.method === 'post') identities.push(requestId);
            return { config, headers: {}, status: 200, statusText: 'OK', data: { request_id: requestId, action: 'stop', status: 'queued', result: null, error: null } };
        } });
        const first = expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('still pending');
        await vi.advanceTimersByTimeAsync(61_000);
        await first;
        const retry = expect(sendOperatorCommand(api, connection, { action: 'stop' })).rejects.toThrow('still pending');
        await vi.advanceTimersByTimeAsync(61_000);
        await retry;
        expect(identities).toHaveLength(2);
        expect(identities[0]).toBe(identities[1]);
    } finally { vi.useRealTimers(); }
});
