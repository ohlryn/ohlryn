import axios, { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getBots, getAllGridOrders, invalidateApiCache, controlTrader } from './api';

const connection = { id: 'compat-test', name: 'Binance', url: 'http://localhost:18010', username: 'operator', password: 'fixture' };
const adapter = axios.defaults.adapter;
const reply = (config: InternalAxiosRequestConfig, data: unknown, status = 200) => ({ config, data, status, statusText: String(status), headers: {} });
afterEach(() => { axios.defaults.adapter = adapter; invalidateApiCache(connection.id); });

describe('existing ID/password connections', () => {
    it('negotiates the Ohlryn compatibility prefix and preserves Basic credentials', async () => {
        const seen: InternalAxiosRequestConfig[] = [];
        axios.defaults.adapter = async config => {
            seen.push(config);
            if (config.baseURL?.endsWith('/api/v1')) {
                throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
            }
            return reply(config, config.url === '/bots' ? { bots: [], streams: [] } : [{ order_id: 'doge-order' }]);
        };
        expect(await getBots(connection)).toEqual({ bots: [], streams: [] });
        expect(await getAllGridOrders(connection)).toEqual([{ order_id: 'doge-order' }]);
        expect(seen.map(c => c.baseURL)).toEqual([
            connection.url + '/api/v1', connection.url + '/api/v1/vector', connection.url + '/api/v1/vector',
        ]);
        expect(seen.every(c => c.auth?.username === 'operator' && c.auth.password === 'fixture')).toBe(true);
    });
});

it('keeps legacy servers on their existing API', async () => {
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => reply(config, { bots: [], streams: [] }));
    axios.defaults.adapter = transport;
    await getBots(connection);
    expect(transport).toHaveBeenCalledTimes(1);
    expect(transport.mock.calls[0][0].baseURL).toBe(connection.url + '/api/v1');
});

it('does not negotiate after an authentication failure', async () => {
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => {
        throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 401));
    });
    axios.defaults.adapter = transport;
    await expect(getBots(connection)).rejects.toMatchObject({ response: { status: 401 } });
    expect(transport).toHaveBeenCalledTimes(1);
});

it('invalidates negotiated routes when a saved connection changes', async () => {
    const seen: string[] = [];
    let useLegacy = false;
    axios.defaults.adapter = async config => {
        seen.push(config.baseURL!);
        if (!useLegacy && config.baseURL?.endsWith('/api/v1')) {
            throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
        }
        return reply(config, { bots: [], streams: [] });
    };
    await getBots(connection);
    invalidateApiCache(connection.id);
    useLegacy = true;
    await getBots(connection);
    expect(seen.at(-1)).toBe(connection.url + '/api/v1');
});

it('negotiates before a direct detail-page read', async () => {
    const seen: string[] = [];
    axios.defaults.adapter = async config => {
        seen.push(config.baseURL + config.url!);
        if (config.baseURL?.endsWith('/api/v1')) {
            throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
        }
        return reply(config, config.url === '/bots' ? { bots: [], streams: [] } : []);
    };
    expect(await getAllGridOrders(connection)).toEqual([]);
    expect(seen.at(-1)).toBe(connection.url + '/api/v1/vector/grid_orders');
});

it('routes a control to the native command API once, after read-only negotiation', async () => {
    const writes: InternalAxiosRequestConfig[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') {
            writes.push(config);
            const body = JSON.parse(config.data);
            return reply(config, { request_id: body.request_id, action: body.action, status: 'completed', error: null, result: { paused: true, outcomes: [] } });
        }
        if (config.baseURL?.endsWith('/api/v1')) {
            throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
        }
        return reply(config, { bots: [], streams: [] });
    };
    await controlTrader(connection, 'stop');
    expect(writes).toHaveLength(1);
    expect(writes[0].baseURL + writes[0].url!).toBe(connection.url + '/api/v1/commands');
    expect(JSON.parse(writes[0].data)).toMatchObject({ action: 'stop', request_id: expect.any(String) });
});

it('preserves legacy control routing and body', async () => {
    const writes: InternalAxiosRequestConfig[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') writes.push(config);
        return reply(config, { bots: [], streams: [] });
    };
    await controlTrader(connection, 'stop');
    expect(writes).toHaveLength(1);
    expect(writes[0].baseURL + writes[0].url!).toBe(connection.url + '/api/v1/control');
    expect(JSON.parse(writes[0].data)).toEqual({ action: 'stop' });
});

it('does not send a control when discovery is unauthorized', async () => {
    const methods: string[] = [];
    axios.defaults.adapter = async config => {
        methods.push(config.method!);
        throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 401));
    };
    await expect(controlTrader(connection, 'stop')).rejects.toMatchObject({ response: { status: 401 } });
    expect(methods).toEqual(['get']);
});

it('sends force rebalance to the native inbox with the selected strategy', async () => {
    const { triggerRebalance } = await import('./api');
    const writes: InternalAxiosRequestConfig[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') {
            writes.push(config);
            const body = JSON.parse(config.data);
            return reply(config, { request_id: body.request_id, action: body.action,
                status: 'completed', result: { outcomes: [] }, error: null });
        }
        if (config.baseURL?.endsWith('/api/v1')) {
            throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
        }
        return reply(config, { bots: [], streams: [] });
    };
    await triggerRebalance(connection, 'ranked-carry');
    expect(writes).toHaveLength(1);
    expect(writes[0].baseURL + writes[0].url!).toBe(connection.url + '/api/v1/commands');
    expect(JSON.parse(writes[0].data)).toMatchObject({ action: 'force_rebalance', strategy_id: 'ranked-carry' });
});

it('refuses a 200 that is not a bot list, on either negotiation path', async () => {
    // scheme 없는 base URL 은 상대 경로가 되어 요청이 이 앱의 origin 을 떠나지
    // 않고, SPA fallback 이 `index.html` 을 200 으로 답한다. 예전에는 첫 시도에만
    // 모양 검증이 없어서 그 HTML 이 유효한 `/bots` 응답으로 통과했고, 연결이
    // 저장된 뒤 `data.bots.forEach` 에서 터졌다 -- 원인에서 멀리 떨어진 자리다.
    const html = '<!doctype html><title>Ohlryn Operator Console</title>';

    axios.defaults.adapter = async config => reply(config, html);
    await expect(getBots(connection)).rejects.toThrow(/did not answer with a bot list/);

    invalidateApiCache(connection.id);
    axios.defaults.adapter = async config => {
        if (config.baseURL?.endsWith('/api/v1')) {
            throw new AxiosError('Not found', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 404));
        }
        return reply(config, html);
    };
    await expect(getBots(connection)).rejects.toThrow(/did not answer with a bot list/);
});

it('names the URL that answered wrongly, so the message points at the input', async () => {
    axios.defaults.adapter = async config => reply(config, {});
    await expect(getBots(connection)).rejects.toThrow(connection.url);
});
