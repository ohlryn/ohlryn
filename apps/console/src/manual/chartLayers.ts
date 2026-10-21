import {
    CandlestickSeries,
    HistogramSeries,
    LineSeries,
} from 'lightweight-charts';
import type {
    IChartApi,
    ISeriesApi,
    SeriesType,
    UTCTimestamp,
} from 'lightweight-charts';
import type { ChartCalculation, ChartSetting } from '../types';

const colors = [
    '#60a5fa',
    '#fbbf24',
    '#a78bfa',
    '#2dd4bf',
    '#fb923c',
    '#e879f9',
    '#94a3b8',
];
/** All panes belong to the same chart, so their time scales cannot drift. */
export function addChartLayers(
    chart: IChartApi,
    calculation: ChartCalculation | null,
    settings: ChartSetting[],
) {
    const added: ISeriesApi<SeriesType>[] = [];
    if (!calculation) return () => {};
    const panes = new Map<string, number>();
    const candleGroups = new Set<string>();
    for (const [index, output] of calculation.series.entries()) {
        const setting = settings.find(
            (item) => item.instance_id === output.instance_id,
        );
        if (!setting?.visible || setting.hiddenColumns.includes(output.column))
            continue;
        const paneKey = `${output.instance_id}:${output.pane}`;
        if (output.pane !== 'main' && !panes.has(paneKey))
            panes.set(paneKey, panes.size + 1);
        const pane = output.pane === 'main' ? 0 : panes.get(paneKey)!;
        const common = {
            title: `${setting.id} · ${output.column}`,
            priceLineVisible: false,
            lastValueVisible: false,
        };
        // A partial OHLC selection remains visible as the selected canonical lines.
        const fullOhlc = !['ha_open', 'ha_high', 'ha_low', 'ha_close'].some(
            (column) => setting.hiddenColumns.includes(column),
        );
        if (output.style === 'candle' && fullOhlc) {
            if (candleGroups.has(output.instance_id)) continue;
            candleGroups.add(output.instance_id);
            const columns = ['ha_open', 'ha_high', 'ha_low', 'ha_close'].map(
                (column) =>
                    calculation.series.find(
                        (item) =>
                            item.instance_id === output.instance_id &&
                            item.column === column,
                    ),
            );
            // A candle needs all four canonical OHLC values; never fill missing values.
            if (
                columns.some(
                    (column) =>
                        !column ||
                        setting.hiddenColumns.includes(column.column),
                )
            )
                continue;
            const series = chart.addSeries(
                CandlestickSeries,
                {
                    ...common,
                    upColor: '#2dd4bf',
                    downColor: '#f59e0b',
                    borderVisible: false,
                    wickUpColor: '#2dd4bf',
                    wickDownColor: '#f59e0b',
                },
                pane,
            );
            series.setData(
                columns[0]!.points.map((point, i) => {
                    const values = columns.map(
                        (column) => column!.points[i]?.value,
                    );
                    return values.every(
                        (value): value is number => value != null,
                    )
                        ? {
                              time: point.time as UTCTimestamp,
                              open: values[0],
                              high: values[1],
                              low: values[2],
                              close: values[3],
                          }
                        : { time: point.time as UTCTimestamp };
                }),
            );
            added.push(series);
        } else {
            const points = output.points.map((point) =>
                point.value == null
                    ? { time: point.time as UTCTimestamp }
                    : { time: point.time as UTCTimestamp, value: point.value },
            );
            if (output.style === 'histogram') {
                const series = chart.addSeries(
                    HistogramSeries,
                    { ...common, color: colors[index % colors.length] },
                    pane,
                );
                series.setData(points);
                added.push(series);
            } else {
                const series = chart.addSeries(
                    LineSeries,
                    {
                        ...common,
                        color: colors[index % colors.length],
                        lineWidth: 1,
                        priceScaleId:
                            output.pane === 'main' ? 'right' : undefined,
                    },
                    pane,
                );
                series.setData(points);
                added.push(series);
            }
        }
    }
    chart
        .panes()
        .forEach((pane, index) => pane.setStretchFactor(index === 0 ? 3 : 1));
    return () => {
        for (const series of added.reverse()) chart.removeSeries(series);
    };
}
