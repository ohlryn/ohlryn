import { fireEvent, render, waitFor } from '@testing-library/react';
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
        getVisibleLogicalRange: vi.fn((): { from: number; to: number } | null => null),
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
        timeScale,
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

    it('운영자 진입은 OP 마커로 구분하고 보조 가격선을 그린다', async () => {
        render(
            <TradingChart
                data={candles}
                currentPrice={null}
                trades={[{ ...trade, entry_origin: 'operator' }]}
                guideLines={[{ price: 103, color: '#c4b5fd', title: 'Manual S 0.5', dotted: true }]}
            />,
        );

        await waitFor(() => {
            expect(chartMocks.markerApi.setMarkers).toHaveBeenCalledWith(expect.arrayContaining([
                expect.objectContaining({ time: 1_704_067_200, color: '#a78bfa', text: expect.stringMatching(/^OP L @/) }),
            ]));
            expect(chartMocks.candleSeries.createPriceLine).toHaveBeenCalledWith(expect.objectContaining({ price: 103, title: 'Manual S 0.5', lineStyle: 3 }));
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

    it('설정이 바뀌어 새로 만든 차트에는 봉을 다 그린 뒤에야 live kline을 넣는다', () => {
        const first = { time: 1_704_070_800, open: 104, high: 109, low: 103, close: 108, volume: 15 };
        const { rerender } = render(<TradingChart data={candles} currentPrice={108} liveKline={first} />);
        vi.clearAllMocks();

        // 상세가 캔들보다 늦게 오면 지표 설정과 새 live kline이 같은 렌더에 온다.
        const next = { ...first, close: 109 };
        rerender(
            <TradingChart
                data={candles}
                currentPrice={108}
                liveKline={next}
                chartConfig={{ main_plot: { sma: { color: 'blue' } } }}
            />,
        );

        expect(chartMocks.createChart).toHaveBeenCalled();
        expect(chartMocks.candleSeries.update).toHaveBeenCalledWith(expect.objectContaining({ close: 109 }));
        // 빈 시리즈에 봉 하나를 먼저 넣으면 보이는 범위가 그 봉에서 끝나 과거 끝으로 읽힌다.
        const [drawn] = chartMocks.candleSeries.setData.mock.invocationCallOrder;
        const [live] = chartMocks.candleSeries.update.mock.invocationCallOrder;
        expect(drawn).toBeLessThan(live);
    });

    it('설정과 봉이 같은 렌더에 바뀌면 새 차트에 봉 전체를 그린다 — 마지막 봉만 넣지 않는다', () => {
        const { rerender } = render(<TradingChart data={candles} currentPrice={null} />);
        vi.clearAllMocks();

        const forming = { ...candles[1], close: 108 };
        rerender(
            <TradingChart
                data={[candles[0], forming]}
                currentPrice={null}
                chartConfig={{ main_plot: { sma: { color: 'blue' } } }}
            />,
        );

        expect(chartMocks.createChart).toHaveBeenCalled();
        expect(chartMocks.candleSeries.setData).toHaveBeenCalledWith([
            expect.objectContaining({ time: candles[0].time }),
            expect.objectContaining({ time: forming.time, close: 108 }),
        ]);
        expect(chartMocks.candleSeries.update).not.toHaveBeenCalled();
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

    describe('과거 봉 스크롤(C6)', () => {
        const barWithIndicators = (time: number, close: number, indicators?: Candle['indicators']): Candle =>
            ({ time, open: close, high: close + 1, low: close - 1, close, volume: 1, indicators });

        it('지표 없는 과거 구간과 지표 있는 구간의 경계에 표시를 둔다', async () => {
            const data = [
                barWithIndicators(100, 10), // stored-file bar, no indicators
                barWithIndicators(200, 11), // stored-file bar, no indicators
                barWithIndicators(300, 12, { sma: 1 }), // memory bar, has indicators
                barWithIndicators(400, 13, { sma: 2 }),
            ];
            render(<TradingChart data={data} currentPrice={null} />);

            await waitFor(() => {
                expect(chartMocks.markerApi.setMarkers).toHaveBeenCalledWith(expect.arrayContaining([
                    expect.objectContaining({ time: 300, text: 'history' }),
                ]));
            });
        });

        it('모든 봉이 지표를 가지면(또는 전부 없으면) 경계 표시를 두지 않는다', async () => {
            const allHaveIndicators = [
                barWithIndicators(100, 10, { sma: 1 }),
                barWithIndicators(200, 11, { sma: 2 }),
            ];
            render(<TradingChart data={allHaveIndicators} currentPrice={null} />);

            await waitFor(() => expect(chartMocks.markerApi.setMarkers).toHaveBeenCalled());
            const calls = chartMocks.markerApi.setMarkers.mock.calls as Array<[{ text?: string }[]]>;
            expect(calls.every(([markers]) => markers.every(m => m.text !== 'history'))).toBe(true);
        });

        it('과거 봉이 앞에 붙으면 보이는 범위를 붙은 수만큼 옮겨 같은 봉을 계속 보여준다', () => {
            const bar = (time: number, close: number): Candle => ({ time, open: close, high: close + 1, low: close - 1, close, volume: 1 });
            const held = [bar(200, 11), bar(300, 12)];
            chartMocks.timeScale.getVisibleLogicalRange.mockReturnValue({ from: 0, to: 1 });
            const { rerender } = render(<TradingChart data={held} currentPrice={null} />);

            rerender(<TradingChart data={[bar(100, 10), ...held]} currentPrice={null} />);

            expect(chartMocks.timeScale.setVisibleLogicalRange).toHaveBeenCalledWith({ from: 1, to: 2 });
        });

        it('앞에 붙은 봉이 없으면(전환·새 창) 범위를 옮기지 않는다', () => {
            const bar = (time: number, close: number): Candle => ({ time, open: close, high: close + 1, low: close - 1, close, volume: 1 });
            chartMocks.timeScale.getVisibleLogicalRange.mockReturnValue({ from: 0, to: 1 });
            const { rerender } = render(<TradingChart data={[bar(200, 11), bar(300, 12)]} currentPrice={null} />);
            chartMocks.timeScale.setVisibleLogicalRange.mockClear();

            rerender(<TradingChart data={[bar(500, 1), bar(600, 2)]} currentPrice={null} />);

            expect(chartMocks.timeScale.setVisibleLogicalRange).not.toHaveBeenCalled();
        });

        const rangeHandler = () => chartMocks.timeScale.subscribeVisibleLogicalRangeChange.mock.calls[0][0] as (range: { from: number; to: number } | null) => void;
        // The element the main chart was created in: what a drag or a wheel lands on.
        const scrollChart = () => fireEvent.pointerDown((chartMocks.createChart.mock.calls[0] as unknown[])[0] as HTMLElement);

        it('끌거나 휠을 돌린 뒤 왼쪽 끝 100봉 안쪽으로 보이는 범위가 들어오면 onNearHistoryStart를 부른다', () => {
            const onNearHistoryStart = vi.fn();
            render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} />);

            scrollChart();
            rangeHandler()({ from: 50, to: 150 });

            expect(onNearHistoryStart).toHaveBeenCalledTimes(1);
        });

        it('아무도 움직이지 않은 창은 왼쪽 끝에 가까워도 과거를 묻지 않는다', () => {
            const onNearHistoryStart = vi.fn();
            render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} historyLeadBars={2500} />);

            // 막 연 창은 왼쪽에 한 페이지가 없다. 그래도 열기만 한 페어마다 페이지를 받지 않는다.
            rangeHandler()({ from: 50, to: 150 });

            expect(onNearHistoryStart).not.toHaveBeenCalled();
        });

        it('왼쪽에 남은 봉이 한 페이지보다 적어지면 미리 부른다', () => {
            const onNearHistoryStart = vi.fn();
            render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} historyLeadBars={2500} />);
            scrollChart();

            rangeHandler()({ from: 2501, to: 2651 });
            expect(onNearHistoryStart).not.toHaveBeenCalled();
            rangeHandler()({ from: 2500, to: 2650 });
            expect(onNearHistoryStart).toHaveBeenCalledTimes(1);
        });

        it('보이는 폭이 한 페이지보다 넓으면 그 폭만큼 미리 부른다', () => {
            const onNearHistoryStart = vi.fn();
            render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} historyLeadBars={2500} />);
            scrollChart();

            rangeHandler()({ from: 3001, to: 6001 });
            expect(onNearHistoryStart).not.toHaveBeenCalled();
            rangeHandler()({ from: 3000, to: 6000 });
            expect(onNearHistoryStart).toHaveBeenCalledTimes(1);
        });

        it('다른 페어의 창으로 바뀌면 다시 움직이기 전까지 묻지 않는다', () => {
            const onNearHistoryStart = vi.fn();
            const { rerender } = render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} />);
            scrollChart();

            const other: Candle[] = [{ ...candles[0], time: 1_800_000_000 }, { ...candles[1], time: 1_800_003_600 }];
            rerender(<TradingChart data={other} currentPrice={null} onNearHistoryStart={onNearHistoryStart} />);
            rangeHandler()({ from: 50, to: 150 });
            expect(onNearHistoryStart).not.toHaveBeenCalled();

            scrollChart();
            rangeHandler()({ from: 50, to: 150 });
            expect(onNearHistoryStart).toHaveBeenCalledTimes(1);
        });

        it('왼쪽 끝에서 100봉보다 멀면 onNearHistoryStart를 부르지 않는다', () => {
            const onNearHistoryStart = vi.fn();
            render(<TradingChart data={candles} currentPrice={null} onNearHistoryStart={onNearHistoryStart} />);
            scrollChart();

            rangeHandler()({ from: 500, to: 600 });

            expect(onNearHistoryStart).not.toHaveBeenCalled();
        });
    });
});
