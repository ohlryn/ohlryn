import { render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TradingChart } from './TradingChart';
import type { Candle, TradeHistory } from '../types';

const chartMocks = vi.hoisted(() => {
    const candleSeries = {
        setData: vi.fn(),
        update: vi.fn(),
        createPriceLine: vi.fn(() => ({})),
        removePriceLine: vi.fn(),
        applyOptions: vi.fn(),
        priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
    };
    const lineSeries = {
        setData: vi.fn(),
        applyOptions: vi.fn(),
        priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
    };
    const markerApi = { setMarkers: vi.fn(), markers: vi.fn(() => []) };
    const timeScale = {
        fitContent: vi.fn(),
        getVisibleLogicalRange: vi.fn(() => null),
        setVisibleLogicalRange: vi.fn(),
        subscribeVisibleLogicalRangeChange: vi.fn(),
        unsubscribeVisibleLogicalRangeChange: vi.fn(),
    };
    const chart = {
        addSeries: vi.fn((definition: string) => definition === 'CandlestickSeries' ? candleSeries : lineSeries),
        timeScale: vi.fn(() => timeScale),
        subscribeClick: vi.fn(),
        subscribeCrosshairMove: vi.fn(),
        applyOptions: vi.fn(),
        remove: vi.fn(),
    };
    return {
        candleSeries,
        lineSeries,
        markerApi,
        chart,
        createChart: vi.fn(() => chart),
        createSeriesMarkers: vi.fn(() => markerApi),
    };
});

vi.mock('lightweight-charts', () => ({
    CandlestickSeries: 'CandlestickSeries',
    LineSeries: 'LineSeries',
    createChart: chartMocks.createChart,
    createSeriesMarkers: chartMocks.createSeriesMarkers,
    ColorType: { Solid: 'Solid' },
    CrosshairMode: { Normal: 0 },
}));

const candles: Candle[] = [
    { time: 1_704_067_200, open: 100, high: 105, low: 99, close: 104, volume: 10 },
    { time: 1_704_070_800, open: 104, high: 108, low: 103, close: 107, volume: 12 },
];

const trade: TradeHistory = {
    trade_id: 1,
    pair: 'BTC/USDT',
    side: 'LONG',
    type: 'CLOSED',
    entry_price: 100,
    exit_price: null,
    amount: 1,
    entry_time: '2024-01-01T00:00:00Z',
    exit_time: null,
    pnl: 0,
    pnl_pct: 0,
    exit_reason: null,
    is_open: false,
    leverage: 1,
    fees: 0,
    slippage: 0,
};

describe('TradingChart — Lightweight Charts v5', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        vi.stubGlobal('ResizeObserver', class {
            observe() {}
            unobserve() {}
            disconnect() {}
        });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it('candlestick series와 marker primitive를 v5 API로 생성한다', async () => {
        render(<TradingChart data={candles} currentPrice={null} trades={[trade]} />);

        await waitFor(() => {
            expect(chartMocks.chart.addSeries).toHaveBeenCalledWith('CandlestickSeries', expect.any(Object));
            expect(chartMocks.createSeriesMarkers).toHaveBeenCalledWith(chartMocks.candleSeries);
            expect(chartMocks.markerApi.setMarkers).toHaveBeenCalledWith(expect.arrayContaining([
                expect.objectContaining({ time: 1_704_067_200, shape: 'arrowUp' }),
            ]));
        });
    });

    it('유효한 live kline을 기존 candlestick series에 update한다', async () => {
        const liveKline = { time: 1_704_070_800, open: 104, high: 109, low: 103, close: 108, volume: 15 };

        render(<TradingChart data={candles} currentPrice={108} liveKline={liveKline} />);

        await waitFor(() => {
            expect(chartMocks.candleSeries.update).toHaveBeenCalledWith({
                time: liveKline.time,
                open: liveKline.open,
                high: liveKline.high,
                low: liveKline.low,
                close: liveKline.close,
            });
        });
    });

    describe('데이터 갱신', () => {
        const bar = (time: number, close: number): Candle => ({ time, open: close, high: close + 1, low: close - 1, close, volume: 1 });
        const base = [bar(100, 10), bar(200, 11), bar(300, 12)];

        it('변경이 없으면 다시 그리지 않는다', () => {
            const { rerender } = render(<TradingChart data={base} currentPrice={null} />);
            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(1);

            // 같은 봉으로 이루어진 새 배열(polling이 변경 없이 돌려주는 경우).
            rerender(<TradingChart data={[...base]} currentPrice={null} />);

            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(1);
            expect(chartMocks.candleSeries.update).not.toHaveBeenCalled();
        });

        it('마지막 봉이 바뀌고 새 봉이 붙으면 setData 없이 그 봉들만 update한다', () => {
            const { rerender } = render(<TradingChart data={base} currentPrice={null} />);

            rerender(<TradingChart data={[base[0], base[1], bar(300, 13), bar(400, 14)]} currentPrice={null} />);

            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(1);
            expect(chartMocks.candleSeries.update.mock.calls.map(([point]) => (point as { time: number }).time)).toEqual([300, 400]);
        });

        it('앞쪽 봉이 바뀐 새 창이면 전체를 다시 그린다', () => {
            const { rerender } = render(<TradingChart data={base} currentPrice={null} />);

            rerender(<TradingChart data={[bar(100, 99), bar(200, 98), bar(300, 97)]} currentPrice={null} />);

            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(2);
            expect(chartMocks.candleSeries.update).not.toHaveBeenCalled();
        });

        it('봉이 하나뿐일 때 다른 창이 와도 그 봉에 이어 붙이지 않는다', () => {
            const { rerender } = render(<TradingChart data={[bar(100, 10)]} currentPrice={null} />);

            rerender(<TradingChart data={[bar(500, 1), bar(600, 2)]} currentPrice={null} />);

            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(2);
            expect(chartMocks.candleSeries.update).not.toHaveBeenCalled();
        });

        it('update가 거부되면 전체를 다시 그려 복구한다', () => {
            const { rerender } = render(<TradingChart data={base} currentPrice={null} />);
            chartMocks.candleSeries.update.mockImplementationOnce(() => { throw new Error('Cannot update oldest data'); });

            rerender(<TradingChart data={[...base, bar(400, 14)]} currentPrice={null} />);

            expect(chartMocks.candleSeries.setData).toHaveBeenCalledTimes(2);
        });
    });
});
