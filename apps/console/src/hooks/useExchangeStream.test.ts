import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { HIDDEN_TAB_CLOSE_MS, useExchangeStream } from './useExchangeStream';
import { setPageVisibility } from '../test/pageVisibility';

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

    it('Bybit USDC 무기한 계약은 PERP 시세를 구독한다', () => {
        vi.stubGlobal('WebSocket', MockWebSocket);
        renderHook(() => useExchangeStream('bybit', 'BTC/USDC:USDC', '1m'));
        const socket = MockWebSocket.instances[0];
        socket.onopen?.();
        expect(JSON.parse(socket.send.mock.calls[0][0]).args).toEqual(['kline.1.BTCPERP', 'tickers.BTCPERP']);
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

    describe('숨긴 탭', () => {
        const render = () => renderHook(() => useExchangeStream(
            'binance', 'PAXG/USDT:USDT', '1m', undefined, undefined, undefined, null, null, true,
        ));

        afterEach(() => { vi.useRealTimers(); });

        it('숨김이 grace 동안 이어지면 WebSocket을 닫고 보이면 다시 연결한다', () => {
            vi.useFakeTimers();
            vi.stubGlobal('WebSocket', MockWebSocket);
            render();
            expect(MockWebSocket.instances).toHaveLength(1);
            const first = MockWebSocket.instances[0];

            act(() => { setPageVisibility('hidden'); });
            act(() => { vi.advanceTimersByTime(HIDDEN_TAB_CLOSE_MS - 1); });
            expect(first.close).not.toHaveBeenCalled();

            act(() => { vi.advanceTimersByTime(1); });
            expect(first.close).toHaveBeenCalledTimes(1);
            expect(MockWebSocket.instances).toHaveLength(1);

            act(() => { setPageVisibility('visible'); });
            expect(MockWebSocket.instances).toHaveLength(2);
        });

        it('grace 안에 다시 보이면 연결을 유지한다', () => {
            vi.useFakeTimers();
            vi.stubGlobal('WebSocket', MockWebSocket);
            render();
            const first = MockWebSocket.instances[0];

            act(() => { setPageVisibility('hidden'); });
            act(() => { vi.advanceTimersByTime(HIDDEN_TAB_CLOSE_MS - 1_000); });
            act(() => { setPageVisibility('visible'); });
            act(() => { vi.advanceTimersByTime(HIDDEN_TAB_CLOSE_MS * 2); });

            expect(first.close).not.toHaveBeenCalled();
            expect(MockWebSocket.instances).toHaveLength(1);
        });

        it('숨긴 채 열린 탭은 grace가 지나면 연결을 닫는다', () => {
            vi.useFakeTimers();
            vi.stubGlobal('WebSocket', MockWebSocket);
            setPageVisibility('hidden');
            render();
            const first = MockWebSocket.instances[0];

            act(() => { vi.advanceTimersByTime(HIDDEN_TAB_CLOSE_MS); });

            expect(first.close).toHaveBeenCalledTimes(1);
        });
    });
});
