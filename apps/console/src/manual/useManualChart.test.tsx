import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useManualChartData } from './useManualChart';
const api = vi.hoisted(() => ({
    getManualChartCapabilities: vi.fn(),
    getManualChartPage: vi.fn(),
    getManualCandles: vi.fn(),
    getManualChartIndicators: vi.fn(),
}));
vi.mock('../services/api', () => api);
const connection = { id: 'mock', name: 'mock', url: 'http://localhost:19000' };
const candle = (time: number) => ({
    time,
    open: 1,
    high: 2,
    low: 0,
    close: 1,
    volume: 1,
});
beforeEach(() => {
    vi.resetAllMocks();
    api.getManualChartCapabilities.mockResolvedValue({
        version: 1,
        timeframes: [{ id: '1h', supported: true }],
        indicators: [],
        limits: { instances: 10, series: 100, window_bars: 5000 },
    });
});
it('prepends, deduplicates and preserves history on latest polling', async () => {
    api.getManualChartPage
        .mockResolvedValueOnce({
            candles: [candle(3), candle(4)],
            next_before: 3,
            has_more: null,
        })
        .mockResolvedValueOnce({
            candles: [candle(1), candle(2), candle(3)],
            next_before: 1,
            has_more: null,
        });
    const { result } = renderHook(() =>
        useManualChartData(connection, 'BTC', '1h'),
    );
    await waitFor(() => expect(result.current.candles).toHaveLength(2));
    await act(() => result.current.loadMore());
    expect(result.current.candles.map((c) => c.time)).toEqual([1, 2, 3, 4]);
});
it('keeps the original chart on an old server', async () => {
    api.getManualChartCapabilities.mockRejectedValue({
        response: { status: 404 },
    });
    api.getManualCandles.mockResolvedValue([candle(3)]);
    const { result } = renderHook(() =>
        useManualChartData(connection, 'BTC', '1h'),
    );
    await waitFor(() => expect(result.current.mode).toBe('legacy'));
    await waitFor(() => expect(result.current.candles).toHaveLength(1));
    expect(api.getManualChartPage).not.toHaveBeenCalled();
});
it('discards a stale response after switching instruments', async () => {
    let finish!: (data: unknown) => void;
    api.getManualChartPage
        .mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    finish = resolve;
                }),
        )
        .mockResolvedValue({
            candles: [candle(9)],
            next_before: 9,
            has_more: null,
        });
    const { result, rerender } = renderHook(
        ({ symbol }) => useManualChartData(connection, symbol, '1h'),
        { initialProps: { symbol: 'BTC' } },
    );
    await waitFor(() =>
        expect(api.getManualChartPage).toHaveBeenCalledTimes(1),
    );
    rerender({ symbol: 'ETH' });
    await waitFor(() => expect(result.current.candles[0]?.time).toBe(9));
    await act(async () =>
        finish({ candles: [candle(2)], next_before: 2, has_more: null }),
    );
    expect(result.current.candles[0]?.time).toBe(9);
});

it('pauses after three empty windows and preserves the failed cursor for retry', async () => {
    api.getManualChartPage.mockResolvedValueOnce({
        candles: [candle(10)],
        next_before: 10,
        has_more: null,
    });
    const { result } = renderHook(() =>
        useManualChartData(connection, 'BTC', '1h'),
    );
    await waitFor(() => expect(result.current.candles).toHaveLength(1));
    for (const cursor of [9, 8, 7])
        api.getManualChartPage.mockResolvedValueOnce({
            candles: [],
            next_before: cursor,
            has_more: null,
            boundary_reason: 'empty_window',
        });
    await act(() => result.current.loadMore());
    expect(api.getManualChartPage).toHaveBeenCalledTimes(4);
    expect(result.current.historyPaused).toBe(true);
    api.getManualChartPage.mockRejectedValueOnce(new Error('rate limit'));
    await act(() => result.current.loadMore());
    expect(result.current.error).toBe('rate limit');
    expect(result.current.page?.next_before).toBe(7);
    api.getManualChartPage.mockResolvedValueOnce({
        candles: [candle(6)],
        next_before: 6,
        has_more: false,
    });
    await act(() => result.current.loadMore());
    expect(api.getManualChartPage.mock.calls.at(-1)?.[3]).toBe(7);
    expect(result.current.page?.has_more).toBe(false);
});

it('indicator responses replace one revision and discard results from a previous instrument', async () => {
    const { useChartCalculation } = await import('./useManualChart');
    const setting = {
        id: 'sma',
        instance_id: 'one',
        params: { length: 10 },
        visible: true,
        hiddenColumns: [],
    };
    const rows = [candle(1), candle(2)];
    let finish!: (data: unknown) => void;
    api.getManualChartIndicators.mockImplementationOnce(
        () =>
            new Promise((resolve) => {
                finish = resolve;
            }),
    );
    const { result, rerender } = renderHook(
        ({ symbol }) =>
            useChartCalculation(
                connection,
                symbol,
                '1h',
                rows,
                [setting],
                true,
            ),
        { initialProps: { symbol: 'BTC' } },
    );
    await waitFor(() =>
        expect(api.getManualChartIndicators).toHaveBeenCalledTimes(1),
    );
    api.getManualChartIndicators.mockResolvedValueOnce({
        spec_hash: 'new',
        calculation_origin: 1,
        input_end: 2,
        series: [],
        status: 'ready',
    });
    rerender({ symbol: 'ETH' });
    await waitFor(() =>
        expect(result.current.calculation?.spec_hash).toBe('new'),
    );
    await act(async () =>
        finish({
            spec_hash: 'old',
            calculation_origin: 1,
            input_end: 2,
            series: [],
            status: 'ready',
        }),
    );
    expect(result.current.calculation?.spec_hash).toBe('new');
});
