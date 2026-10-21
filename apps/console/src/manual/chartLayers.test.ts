import { expect, it, vi } from 'vitest';
import {
    CandlestickSeries,
    LineSeries,
    type IChartApi,
} from 'lightweight-charts';
import { addChartLayers } from './chartLayers';
import type { ChartCalculation } from '../types';
it('shows full Heikin Ashi as candles and a partial output selection as canonical lines', () => {
    const data = vi.fn();
    const addSeries = vi.fn((definition: unknown) => { void definition; return { setData: data }; });
    const chart = {
        addSeries,
        panes: () => [{ setStretchFactor: vi.fn() }],
        removeSeries: vi.fn(),
    } as unknown as IChartApi;
    const calculation: ChartCalculation = {
        spec_hash: 'one',
        calculation_origin: 1,
        input_end: 1,
        status: 'ready',
        series: ['ha_open', 'ha_high', 'ha_low', 'ha_close'].map(
            (column, index) => ({
                instance_id: 'ha',
                column,
                pane: 'separate',
                style: 'candle',
                points: [{ time: 1, value: [10, 12, 8, 11][index] }],
                status: 'ready',
            }),
        ),
    };
    const setting = {
        id: 'heikin_ashi',
        instance_id: 'ha',
        params: {},
        visible: true,
        hiddenColumns: [],
    };
    addChartLayers(chart, calculation, [setting])();
    expect(addSeries.mock.calls[0]?.[0]).toBe(CandlestickSeries);
    expect(data).toHaveBeenLastCalledWith([
        { time: 1, open: 10, high: 12, low: 8, close: 11 },
    ]);
    addSeries.mockClear();
    data.mockClear();
    addChartLayers(chart, calculation, [
        { ...setting, hiddenColumns: ['ha_open'] },
    ]);
    expect(addSeries).toHaveBeenCalledTimes(3);
    expect(addSeries.mock.calls.every((call) => call[0] === LineSeries)).toBe(
        true,
    );
    expect(data).toHaveBeenNthCalledWith(1, [{ time: 1, value: 12 }]);
});
