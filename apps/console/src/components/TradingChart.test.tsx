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
});
