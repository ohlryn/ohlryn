import axios, { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { afterEach, expect, it, vi } from 'vitest';

import { getAllGridOrders, getAllPositions, getBots, getRiskStatus, invalidateApiCache, controlTrader, deleteManualCashFlowWindow, getCandlesPeriod, adoptResidual, resumePortfolio, releaseManual, sendManualOrder, getManual, getManualQuote, getManualCandles, getEntryBlocks, setManualExit, removeManualExit, watchInstrument, cancelManualOrder, blockEntries, liftEntryBlock } from './api';

const connection = { id: 'surface-test', name: 'Bot A', url: 'http://localhost:18010', username: 'operator', password: 'fixture' };
const adapter = axios.defaults.adapter;
const reply = (config: InternalAxiosRequestConfig, data: unknown, status = 200) => ({ config, data, status, statusText: String(status), headers: {} });
const receipt = (config: InternalAxiosRequestConfig) => {
    const body = JSON.parse(config.data);
    return reply(config, { request_id: body.request_id, action: body.action, status: 'completed', error: null, result: { paused: true, outcomes: [] } });
};
afterEach(() => { axios.defaults.adapter = adapter; invalidateApiCache(connection.id); });

it('reads the screen from the console surface, with Basic credentials', async () => {
    const seen: InternalAxiosRequestConfig[] = [];
    axios.defaults.adapter = async config => {
        seen.push(config);
        return reply(config, config.url === '/bots' ? { bots: [], streams: [] } : [{ order_id: 'doge-order' }]);
    };

    expect(await getBots(connection)).toEqual({ bots: [], streams: [] });
    expect(await getAllGridOrders(connection)).toEqual([{ order_id: 'doge-order' }]);
    expect(seen.map(c => c.baseURL)).toEqual([
        connection.url + '/api/v1/console',
        connection.url + '/api/v1/console',
    ]);
    expect(seen.every(c => c.auth?.username === 'operator' && c.auth.password === 'fixture')).toBe(true);
});

it('asks once, with no round-trip spent discovering which API answers', async () => {
    // 예전에는 매 연결이 404 하나를 지불해 레거시인지 Ohlryn 인지 알아냈다.
    // 콘솔이 봇과 같은 레포에서 오므로 알아낼 것이 없다.
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => reply(config, { bots: [], streams: [] }));
    axios.defaults.adapter = transport;

    await getBots(connection);

    expect(transport).toHaveBeenCalledTimes(1);
    expect(transport.mock.calls[0][0].baseURL).toBe(connection.url + '/api/v1/console');
});

it('sends every control to the engine command inbox', async () => {
    // 제어는 화면의 표면이 아니라 엔진의 공개 표면에 있다. 예전에는 라우트마다
    // 레거시 POST 구현이 하나씩 더 있었고, 그것들은 Ohlryn 봇에 존재하지 않는
    // 경로였다.
    const writes: InternalAxiosRequestConfig[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') { writes.push(config); return receipt(config); }
        return reply(config, { bots: [], streams: [] });
    };

    await controlTrader(connection, 'stop');
    await deleteManualCashFlowWindow(connection, 7);

    expect(writes.map(w => w.baseURL + w.url!)).toEqual([
        connection.url + '/api/v1/commands',
        connection.url + '/api/v1/commands',
    ]);
    expect(JSON.parse(writes[0].data)).toMatchObject({ action: 'stop', request_id: expect.any(String) });
    expect(JSON.parse(writes[1].data)).toMatchObject({ action: 'manual_cash_flow_delete', window_id: 7 });
});

it('sends a control once and lets the refusal stand', async () => {
    // 제어 앞에 읽기를 하나 끼우던 것은 mutation 을 엉뚱한 backend 로 보내지
    // 않으려는 장치였다. 표면이 하나면 엉뚱한 backend 가 없으므로 곧장 보내고,
    // 거절은 서버가 한다. 다시 시도하지 않는다.
    const methods: string[] = [];
    axios.defaults.adapter = async config => {
        methods.push(config.method!);
        throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 401));
    };

    await expect(controlTrader(connection, 'stop')).rejects.toMatchObject({ response: { status: 401 } });
    expect(methods).toEqual(['post']);
});

it('surfaces an authentication failure rather than trying somewhere else', async () => {
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => {
        throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, reply(config, {}, 401));
    });
    axios.defaults.adapter = transport;

    await expect(getBots(connection)).rejects.toMatchObject({ response: { status: 401 } });
    expect(transport).toHaveBeenCalledTimes(1);
});

it('drops cached instances when a saved connection changes', async () => {
    const seen: string[] = [];
    axios.defaults.adapter = async config => { seen.push(config.baseURL!); return reply(config, { bots: [], streams: [] }); };

    await getBots(connection);
    invalidateApiCache(connection.id);
    await getBots(connection);

    expect(seen).toHaveLength(2);
});

it('refuses a 200 that is not a bot list', async () => {
    // scheme 없는 base URL 은 상대 경로가 되어 요청이 이 앱의 origin 을 떠나지
    // 않고, SPA fallback 이 `index.html` 을 200 으로 답한다. 그 HTML 이 유효한
    // `/bots` 응답으로 통과하면 연결이 저장된 뒤 `data.bots.forEach` 에서
    // 터진다 -- 원인에서 멀리 떨어진 자리다.
    axios.defaults.adapter = async config => reply(config, '<!doctype html><title>Ohlryn Operator Console</title>');
    await expect(getBots(connection)).rejects.toThrow(/did not answer with a bot list/);
});

it('names the URL that answered wrongly, so the message points at the input', async () => {
    axios.defaults.adapter = async config => reply(config, {});
    await expect(getBots(connection)).rejects.toThrow(connection.url);
});


it('같은 데이터를 동시에 요청하는 호출은 네트워크 요청 1회로 합쳐진다', async () => {
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => reply(config, config.url === '/bots' ? { bots: [], streams: [] } : []));
    axios.defaults.adapter = transport;

    await Promise.all([
        getBots(connection), getBots(connection),
        getRiskStatus(connection), getRiskStatus(connection), getRiskStatus(connection),
        getAllPositions(connection), getAllPositions(connection),
    ]);

    expect(transport.mock.calls.map(([config]) => config.url).sort()).toEqual(['/bots', '/positions', '/risk_status']);
});

it('다른 연결의 같은 요청은 합치지 않는다', async () => {
    const other = { ...connection, id: 'surface-test-2', url: 'http://localhost:18011' };
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => reply(config, []));
    axios.defaults.adapter = transport;

    await Promise.all([getRiskStatus(connection), getRiskStatus(other)]);
    invalidateApiCache(other.id);

    expect(transport).toHaveBeenCalledTimes(2);
});

it('fresh 요청은 이미 진행 중인 요청과 합치지 않는다', async () => {
    const transport = vi.fn(async (config: InternalAxiosRequestConfig) => reply(config, []));
    axios.defaults.adapter = transport;

    await Promise.all([getAllPositions(connection), getAllPositions(connection, undefined, { fresh: true })]);

    expect(transport).toHaveBeenCalledTimes(2);
});

it('기간 캔들 요청에 구버전 서버가 기간을 무시한 맨 배열로 답해도 깨지지 않는다(C6-R Minor)', async () => {
    // A server that does not know start/end ignores them and answers in its
    // old shape -- a bare array, never the {candles, truncated} wrapper.
    const legacyCandles = [{ time: 1, open: 1, high: 1, low: 1, close: 1, volume: 1 }];
    axios.defaults.adapter = async config => reply(config, legacyCandles);

    const result = await getCandlesPeriod(connection, 'BTC/USDT:USDT', 0, 100);

    expect(result).toEqual({ candles: legacyCandles, truncated: false });
});

it('기간 캔들 요청에 새 서버가 {candles, truncated}로 답하면 그대로 돌려준다', async () => {
    const body = { candles: [{ time: 1, open: 1, high: 1, low: 1, close: 1, volume: 1 }], truncated: true };
    axios.defaults.adapter = async config => reply(config, body);

    const result = await getCandlesPeriod(connection, 'BTC/USDT:USDT', 0, 100);

    expect(result).toEqual(body);
});

it('수동 보유분은 콘솔 표면에서 읽고, 명령은 manual owner 이름으로 엔진 inbox에 보낸다', async () => {
    const writes: Record<string, unknown>[] = [];
    const reads: string[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') { writes.push(JSON.parse(config.data)); return receipt(config); }
        reads.push(`${config.baseURL}${config.url}`);
        return reply(config, { owner: 'manual', instruments: [], observed_at: null, holdings: [], residuals: [] });
    };

    await getManual(connection);
    // 2026-10-13 PAXG: 화면이 본 부호 있는 차이를 그대로 등록한다.
    await adoptResidual(connection, 'PAXG/USDT:USDT', 0.002);
    await adoptResidual(connection, 'BTC/USDT:USDT', -0.5);
    // Entered by hand for a strategy: booked to that strategy.
    await adoptResidual(connection, 'SPY', 3, 'lt');
    await resumePortfolio(connection, 'lt');
    await releaseManual(connection, 'PAXG/USDT:USDT');
    await sendManualOrder(connection, 'PAXG/USDT:USDT', { action: 'manual_entry', side: 'long', amount: 0.01 });

    expect(reads).toEqual([connection.url + '/api/v1/console/manual']);
    writes.forEach(write => { expect(typeof write.request_id).toBe('string'); delete write.request_id; });
    expect(writes).toEqual([
        { action: 'adopt_residual', instrument_id: 'PAXG/USDT:USDT', side: 'long', amount: 0.002 },
        { action: 'adopt_residual', instrument_id: 'BTC/USDT:USDT', side: 'short', amount: 0.5 },
        { action: 'adopt_residual', instrument_id: 'SPY', side: 'long', amount: 3, strategy_id: 'lt' },
        { action: 'resume_portfolio', strategy_id: 'lt' },
        { action: 'release_manual', instrument_id: 'PAXG/USDT:USDT' },
        { action: 'manual_entry', instrument_id: 'PAXG/USDT:USDT', side: 'long', amount: 0.01, strategy_id: 'manual' },
    ]);
});

it('수동 거래 화면의 읽기는 쿼리로 종목을 넘기고, 단계·관심·금지 명령은 서버가 받는 필드만 싣는다', async () => {
    const writes: Record<string, unknown>[] = [];
    const reads: { url: string; params: unknown }[] = [];
    axios.defaults.adapter = async config => {
        if (config.method === 'post') { writes.push(JSON.parse(config.data)); return receipt(config); }
        reads.push({ url: `${config.baseURL}${config.url}`, params: config.params });
        return reply(config, []);
    };

    await getManualQuote(connection, 'SOL/USDT:USDT');
    await getManualCandles(connection, 'SOL/USDT:USDT', '4h', 300);
    await getEntryBlocks(connection);
    await setManualExit(connection, 'SOL/USDT:USDT', { exit_id: 'e1', role: 'tp', kind: 'limit', price: 120, size: 0.5 });
    await removeManualExit(connection, 'SOL/USDT:USDT', 'e1');
    await watchInstrument(connection, 'ETH/USDT:USDT', false);
    await cancelManualOrder(connection, 'oh1_a');
    await blockEntries(connection, { scope: 'bot', duration_seconds: 3600, cancel_pending: true, include_operator: false });
    await liftEntryBlock(connection, 3);

    const console = connection.url + '/api/v1/console';
    expect(reads).toEqual([
        { url: `${console}/manual/quote`, params: { instrument: 'SOL/USDT:USDT' } },
        { url: `${console}/manual/candles`, params: { instrument: 'SOL/USDT:USDT', timeframe: '4h', limit: 300 } },
        { url: `${console}/entry_blocks`, params: undefined },
    ]);
    writes.forEach(write => { delete write.request_id; });
    expect(writes).toEqual([
        { action: 'manual_exit_set', instrument_id: 'SOL/USDT:USDT', exit_id: 'e1', role: 'tp', kind: 'limit', price: 120, size: 0.5 },
        { action: 'manual_exit_remove', instrument_id: 'SOL/USDT:USDT', exit_id: 'e1' },
        { action: 'manual_watch', instrument_id: 'ETH/USDT:USDT', watch: false },
        { action: 'cancel_order', strategy_id: 'manual', client_order_id: 'oh1_a' },
        { action: 'block_entries', scope: 'bot', duration_seconds: 3600, cancel_pending: true, include_operator: false },
        { action: 'lift_entry_block', block_id: 3 },
    ]);
});
