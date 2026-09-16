import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useExchangeStream } from './useExchangeStream';

class MockWebSocket {
    static instances: MockWebSocket[] = [];
    static OPEN = 1;

    readyState = MockWebSocket.OPEN;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onclose: (() => void) | null = null;
    onerror: (() => void) | null = null;
    close = vi.fn();
    send = vi.fn();

    url: string;

    constructor(url: string) {
        this.url = url;
        MockWebSocket.instances.push(this);
    }
}

describe('useExchangeStream', () => {
    afterEach(() => {
        MockWebSocket.instances = [];
        vi.unstubAllGlobals();
    });

    it('봇이 stop 상태이면 거래소 WebSocket을 열지 않는다', () => {
        vi.stubGlobal('WebSocket', MockWebSocket);

        renderHook(() => useExchangeStream(
            'binance',
            'PAXG/USDT:USDT',
            '1m',
            undefined,
            undefined,
            undefined,
            null,
            null,
            false,
        ));

        expect(MockWebSocket.instances).toHaveLength(0);
    });

    it('running에서 stop으로 바뀌면 열린 WebSocket을 닫고 live kline을 비운다', () => {
        vi.stubGlobal('WebSocket', MockWebSocket);

        const { result, rerender } = renderHook(
            ({ enabled }) => useExchangeStream(
                'binance',
                'PAXG/USDT:USDT',
                '1m',
                undefined,
                undefined,
                undefined,
                null,
                null,
                enabled,
            ),
            { initialProps: { enabled: true } },
        );

        expect(MockWebSocket.instances).toHaveLength(1);

        rerender({ enabled: false });

        expect(MockWebSocket.instances[0].close).toHaveBeenCalled();
        expect(result.current).toEqual({ price: null, kline: null });
    });

    it('활성 source가 바뀌면 이전 source의 가격과 kline을 즉시 숨긴다', () => {
        vi.stubGlobal('WebSocket', MockWebSocket);

        const { result, rerender } = renderHook(
            ({ pair }) => useExchangeStream('binance', pair, '1m'),
            { initialProps: { pair: 'BTC/USDT:USDT' } },
        );
        const staleMessage = MockWebSocket.instances[0].onmessage;
        act(() => {
            staleMessage?.({
                data: JSON.stringify({ data: { k: { s: 'BTCUSDT', t: 1_000, o: '100', h: '102', l: '99', c: '101', v: '5' } } }),
            });
        });
        expect(result.current.price).toBe(101);

        rerender({ pair: 'ETH/USDT:USDT' });

        expect(result.current).toEqual({ price: null, kline: null });
        act(() => {
            staleMessage?.({
                data: JSON.stringify({ data: { k: { s: 'BTCUSDT', t: 2_000, o: '101', h: '103', l: '100', c: '102', v: '6' } } }),
            });
        });
        expect(result.current).toEqual({ price: null, kline: null });
    });
});
