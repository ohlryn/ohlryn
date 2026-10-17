import { CandlestickSeries, createChart, createSeriesMarkers, ColorType, CrosshairMode, LineSeries } from 'lightweight-charts';
import type { IChartApi, ISeriesApi, ISeriesMarkersPluginApi, CandlestickData, LineData, UTCTimestamp, IPriceLine, LogicalRange, SeriesMarker, Time } from 'lightweight-charts';
import { useEffect, useMemo, useRef, useState, useCallback } from 'react';
import type { Candle, ChartsConfig, TradeHistory, GridOrder, Position, Order, RiskReferenceTrade } from '../types';
import { shouldApplyLiveKline, type LiveKline } from '../utils/liveKline';
import { toLineWidth, dedupeByTime } from '../utils/chart';

export type ReferenceMode = 'none' | 'fullbt';

interface TradingChartProps {
    data: Candle[];
    currentPrice: number | null;
    liveKline?: LiveKline | null;
    chartConfig?: ChartsConfig;
    trades?: TradeHistory[];
    gridOrders?: GridOrder[];
    position?: Position | null;
    activeOrders?: Order[];
    pricePrecision?: number;
    onTradeClick?: (trade: TradeHistory, x: number, y: number) => void;
    onRefTradeClick?: (trade: RiskReferenceTrade, x: number, y: number) => void;
    referenceTrades?: RiskReferenceTrade[];
    referenceMode?: ReferenceMode;
    diffOnly?: boolean;
    /**
     * Fewer loaded bars than `historyLeadBars` (and at least a screen, at
     * least `NEAR_HISTORY_START_BARS`) are left of the visible range, after
     * someone has scrolled or zoomed this window.
     */
    onNearHistoryStart?: () => void;
    /** How much loaded history to keep ahead of a scroll-back: a page, so the next one is asked for while this one is still being looked at. */
    historyLeadBars?: number;
    /** Prices to mark that belong to nothing on this chart's own position: an entry plan, the operator's manual holding. */
    guideLines?: GuideLine[];
}

export interface GuideLine { price: number; color: string; title: string; dotted?: boolean }

/** Operator entries and exits stand out from the strategy's own. */
const OPERATOR_COLOR = '#a78bfa';

/**
 * The least lead before the left edge of what is loaded that triggers a
 * scroll-back page. A page takes a second or two to arrive, and a steady drag
 * covers a screen in well under that: a hundred bars, or a screen, left the
 * drag waiting at the edge for every page. The lead a caller asks for
 * (`historyLeadBars`) is what keeps it from getting there.
 */
const NEAR_HISTORY_START_BARS = 100;

// Map CSS color names to hex colors that render well on dark backgrounds
const COLOR_MAP: Record<string, string> = {
    blue: '#2196F3', red: '#F44336', green: '#4CAF50', orange: '#FF9800',
    purple: '#9C27B0', yellow: '#FFEB3B', cyan: '#00BCD4', pink: '#E91E63',
    white: '#FFFFFF', lightblue: '#03A9F4', lightgreen: '#8BC34A',
};
const resolveColor = (color?: string): string => {
    if (!color) return '#888';
    return COLOR_MAP[color.toLowerCase()] || color;
};

export const TradingChart = ({ data, currentPrice, liveKline, chartConfig, trades, gridOrders, position, activeOrders, pricePrecision = 2, onTradeClick, onRefTradeClick, referenceTrades, referenceMode = 'none', diffOnly = false, onNearHistoryStart, historyLeadBars = 0, guideLines }: TradingChartProps) => {
    const mainChartContainerRef = useRef<HTMLDivElement>(null);
    const subChartContainersRef = useRef<Map<string, HTMLDivElement>>(new Map());
    const chartRef = useRef<IChartApi | null>(null);
    const subChartsRef = useRef<Map<string, IChartApi>>(new Map());
    const candlestickSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
    const seriesMarkersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
    const allIndicatorSeriesRef = useRef<Map<string, ISeriesApi<"Line">>>(new Map());

    // Bump on chart re-init to force price line useEffects to re-run
    const [chartVersion, setChartVersion] = useState(0);
    // Bumped when the candle series is replaced, in the same commit -- unlike
    // `chartVersion`, which the next render sees.
    const seriesGenerationRef = useRef(0);
    const lastFitVersionRef = useRef(-1);
    const visibleLogicalRangeRef = useRef<LogicalRange | null>(null);
    // Read from inside the time-scale handler below without that handler's
    // effect depending on (and re-subscribing over) the caller's own identity.
    const onNearHistoryStartRef = useRef(onNearHistoryStart);
    useEffect(() => { onNearHistoryStartRef.current = onNearHistoryStart; }, [onNearHistoryStart]);
    const historyLeadBarsRef = useRef(historyLeadBars);
    useEffect(() => { historyLeadBarsRef.current = historyLeadBars; }, [historyLeadBars]);
    // Whether someone has moved this window. A lead of a page is more than a
    // freshly opened window holds to the left of where it opens, so without
    // this every pair opened would ask for a page nobody scrolled to.
    const scrolledRef = useRef(false);
    useEffect(() => {
        const element = mainChartContainerRef.current;
        if (!element) return;
        const scrolled = () => { scrolledRef.current = true; };
        const events = ['pointerdown', 'wheel', 'touchstart'] as const;
        for (const name of events) element.addEventListener(name, scrolled, { passive: true });
        return () => { for (const name of events) element.removeEventListener(name, scrolled); };
    }, []);

    // Serialize chartConfig once per render for stable dependency comparison
    const configKey = JSON.stringify(chartConfig ?? null);

    // Price Lines Refs
    const gridLinesRef = useRef<IPriceLine[]>([]);
    const currentPriceLineRef = useRef<IPriceLine | null>(null);
    const positionLineRef = useRef<IPriceLine | null>(null);
    const tpLineRef = useRef<IPriceLine | null>(null);
    const slLineRef = useRef<IPriceLine | null>(null);
    const activeOrderLinesRef = useRef<IPriceLine[]>([]);
    const guideLinesRef = useRef<IPriceLine[]>([]);

    // Refs for click handler (avoids re-subscribing on every render)
    const onTradeClickRef = useRef(onTradeClick);
    onTradeClickRef.current = onTradeClick;
    const onRefTradeClickRef = useRef(onRefTradeClick);
    onRefTradeClickRef.current = onRefTradeClick;
    const tradeByTimeRef = useRef<Map<number, TradeHistory>>(new Map());
    const refTradeByTimeRef = useRef<Map<number, RiskReferenceTrade>>(new Map());

    // Indicator visibility
    const [indicatorVisibility, setIndicatorVisibility] = useState<Record<string, boolean>>({});
    const indicatorVisibilityRef = useRef<Record<string, boolean>>({});

    // Derived sub plot groups
    const subPlotGroups = useMemo(() => {
        if (!chartConfig?.sub_plots) return [];
        return Object.entries(chartConfig.sub_plots)
            .filter(([, v]) => typeof v === 'object' && v !== null)
            .map(([k]) => k);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [configKey]);

    const hasIndicators = useMemo(() => {
        if (!chartConfig) return false;
        const mainCount = Object.keys(chartConfig.main_plot || {}).length;
        const subCount = Object.keys(chartConfig.sub_plots || {}).length;
        return mainCount + subCount > 0;
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [configKey]);

    // Initialize visibility when config changes
    useEffect(() => {
        const vis: Record<string, boolean> = {};
        if (chartConfig?.main_plot) {
            for (const [name, cfg] of Object.entries(chartConfig.main_plot)) {
                if (typeof cfg === 'object' && cfg !== null) vis[`main:${name}`] = true;
            }
        }
        if (chartConfig?.sub_plots) {
            for (const [groupName, group] of Object.entries(chartConfig.sub_plots)) {
                if (typeof group === 'object' && group !== null) {
                    for (const [name, cfg] of Object.entries(group)) {
                        if (typeof cfg === 'object' && cfg !== null) vis[`sub:${groupName}:${name}`] = true;
                    }
                }
            }
        }
        indicatorVisibilityRef.current = vis;
        setIndicatorVisibility(vis);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [configKey]);

    const toggleIndicator = useCallback((key: string) => {
        setIndicatorVisibility(prev => {
            const next = { ...prev, [key]: !prev[key] };
            indicatorVisibilityRef.current = next;
            return next;
        });
    }, []);

    const allIndicatorsVisible = useMemo(() => {
        const keys = Object.keys(indicatorVisibility);
        return keys.length > 0 && keys.every(k => indicatorVisibility[k] !== false);
    }, [indicatorVisibility]);

    const toggleAllIndicators = useCallback((visible: boolean) => {
        setIndicatorVisibility(prev => {
            const next = { ...prev };
            for (const key of Object.keys(next)) next[key] = visible;
            indicatorVisibilityRef.current = next;
            return next;
        });
    }, []);

    // Apply visibility changes to existing series
    useEffect(() => {
        for (const [key, visible] of Object.entries(indicatorVisibility)) {
            const series = allIndicatorSeriesRef.current.get(key);
            if (series) {
                try { series.applyOptions({ visible }); } catch { /* noop */ }
            }
        }
    }, [indicatorVisibility]);

    // Initial Chart Setup
    useEffect(() => {
        if (!mainChartContainerRef.current) return;

        const chart = createChart(mainChartContainerRef.current, {
            layout: {
                background: { type: ColorType.Solid, color: '#1f2937' },
                textColor: '#d1d5db',
            },
            grid: {
                vertLines: { color: '#374151' },
                horzLines: { color: '#374151' },
            },
            width: mainChartContainerRef.current.clientWidth,
            height: mainChartContainerRef.current.clientHeight,
            timeScale: { timeVisible: true, secondsVisible: false },
            crosshair: { mode: CrosshairMode.Normal },
        });

        // Candlestick Series
        const candlestickSeries = chart.addSeries(CandlestickSeries, {
            upColor: '#26a69a', downColor: '#ef5350',
            borderVisible: false,
            wickUpColor: '#26a69a', wickDownColor: '#ef5350',
            priceLineVisible: false, lastValueVisible: false,
            priceFormat: {
                type: 'price',
                precision: pricePrecision,
                minMove: 1 / Math.pow(10, pricePrecision),
            },
        });
        candlestickSeriesRef.current = candlestickSeries;
        seriesGenerationRef.current += 1;
        seriesMarkersRef.current = createSeriesMarkers(candlestickSeries);

        // Main plot indicators
        const newSeriesMap = new Map<string, ISeriesApi<"Line">>();
        if (chartConfig?.main_plot) {
            for (const [name, config] of Object.entries(chartConfig.main_plot)) {
                if (typeof config !== 'object' || config === null) continue;
                const key = `main:${name}`;
                const series = chart.addSeries(LineSeries, {
                    color: resolveColor(config.color),
                    lineWidth: toLineWidth(config.width),
                    title: name,
                    crosshairMarkerVisible: true,
                    priceLineVisible: false,
                    lastValueVisible: false,
                    visible: indicatorVisibilityRef.current[key] !== false,
                });
                newSeriesMap.set(key, series);
            }
        }

        chartRef.current = chart;

        // Click handler (live trade → detail modal, ref trade → popover)
        chart.subscribeClick((param) => {
            if (!param.time) return;
            const clickedTime = param.time as number;
            const trade = tradeByTimeRef.current.get(clickedTime);
            if (trade && onTradeClickRef.current) {
                const sourceEvt = param.sourceEvent as MouseEvent | undefined;
                onTradeClickRef.current(trade, sourceEvt?.clientX ?? 0, sourceEvt?.clientY ?? 0);
                return;
            }
            const refTrade = refTradeByTimeRef.current.get(clickedTime);
            if (refTrade && onRefTradeClickRef.current) {
                const sourceEvent = param.sourceEvent as MouseEvent | undefined;
                if (sourceEvent) {
                    onRefTradeClickRef.current(refTrade, sourceEvent.clientX, sourceEvent.clientY);
                }
            }
        });

        // Hover: pointer cursor on candles with trade/ref markers
        chart.subscribeCrosshairMove((param) => {
            const el = mainChartContainerRef.current;
            if (!el) return;
            const t = param.time as number;
            const hasTrade = t && (tradeByTimeRef.current.has(t) || refTradeByTimeRef.current.has(t));
            el.style.cursor = hasTrade ? 'pointer' : '';
        });

        // Sub charts
        const allCharts: IChartApi[] = [chart];
        const subChartMap = new Map<string, IChartApi>();

        if (chartConfig?.sub_plots) {
            for (const [groupName, group] of Object.entries(chartConfig.sub_plots)) {
                if (typeof group !== 'object' || group === null) continue;
                const subContainer = subChartContainersRef.current.get(groupName);
                if (!subContainer) continue;

                const subChart = createChart(subContainer, {
                    layout: {
                        background: { type: ColorType.Solid, color: '#1f2937' },
                        textColor: '#d1d5db',
                    },
                    grid: {
                        vertLines: { color: '#374151' },
                        horzLines: { color: '#374151' },
                    },
                    width: subContainer.clientWidth,
                    height: subContainer.clientHeight,
                    timeScale: { timeVisible: true, secondsVisible: false },
                    crosshair: { mode: CrosshairMode.Normal },
                });

                for (const [name, config] of Object.entries(group)) {
                    if (typeof config !== 'object' || config === null) continue;
                    const key = `sub:${groupName}:${name}`;
                    const series = subChart.addSeries(LineSeries, {
                        color: resolveColor(config.color),
                        lineWidth: toLineWidth(config.width),
                        title: name,
                        crosshairMarkerVisible: true,
                        priceLineVisible: false,
                        lastValueVisible: false,
                        visible: indicatorVisibilityRef.current[key] !== false,
                    });
                    newSeriesMap.set(key, series);
                }

                subChartMap.set(groupName, subChart);
                allCharts.push(subChart);
            }
        }

        allIndicatorSeriesRef.current = newSeriesMap;
        subChartsRef.current = subChartMap;

        // Time scale sync
        let isSyncing = false;
        const unsubscribers: Array<() => void> = [];
        for (let i = 0; i < allCharts.length; i++) {
            const c = allCharts[i];
            const others = allCharts.filter((_, j) => j !== i);
            const handler = (range: LogicalRange | null) => {
                if (isSyncing || !range) return;
                visibleLogicalRangeRef.current = range;
                isSyncing = true;
                for (const other of others) {
                    try { other.timeScale().setVisibleLogicalRange(range); } catch { /* noop */ }
                }
                isSyncing = false;
                // Only the main chart triggers this -- every chart is kept on
                // the same range by the sync above, so one check per range
                // change is enough.
                const lead = Math.max(NEAR_HISTORY_START_BARS, range.to - range.from, historyLeadBarsRef.current);
                if (i === 0 && scrolledRef.current && range.from <= lead) onNearHistoryStartRef.current?.();
            };
            c.timeScale().subscribeVisibleLogicalRangeChange(handler);
            unsubscribers.push(() => c.timeScale().unsubscribeVisibleLogicalRangeChange(handler));
        }

        // Resize observer
        const resizeObserver = new ResizeObserver(entries => {
            if (entries.length === 0 || !entries[0].target) return;
            const newRect = entries[0].contentRect;
            chart.applyOptions({ width: newRect.width, height: newRect.height });
            for (const subChart of subChartMap.values()) {
                subChart.applyOptions({ width: newRect.width });
            }
        });
        resizeObserver.observe(mainChartContainerRef.current);

        return () => {
            try {
                visibleLogicalRangeRef.current = chart.timeScale().getVisibleLogicalRange() ?? visibleLogicalRangeRef.current;
            } catch { /* noop */ }
            for (const unsub of unsubscribers) unsub();
            resizeObserver.disconnect();
            for (const subChart of subChartMap.values()) {
                subChart.remove();
            }
            chart.remove();
            // Reset all price line refs so they get recreated after chart re-init
            currentPriceLineRef.current = null;
            positionLineRef.current = null;
            tpLineRef.current = null;
            slLineRef.current = null;
            gridLinesRef.current = [];
            activeOrderLinesRef.current = [];
            guideLinesRef.current = [];
            seriesMarkersRef.current = null;
            allIndicatorSeriesRef.current = new Map();
            subChartsRef.current = new Map();
            // Force all price line useEffects to re-run on new chart
            setChartVersion(v => v + 1);
        };
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [configKey, pricePrecision]); // Re-init if config or precision changes

    // Sorted and deduplicated once per data change, not once per live tick.
    const sortedData = useMemo(() => dedupeByTime(data), [data]);
    // What the series on screen were last given, to tell an append from a new window.
    const drawnRef = useRef<{ candles: Candle[]; generation: number } | null>(null);

    // Update Data
    useEffect(() => {
        if (!candlestickSeriesRef.current || sortedData.length === 0) return;

        const drawn = drawnRef.current;
        // A new series, not a new `chartVersion`: the chart is rebuilt in the
        // commit its config changes in, and when the window changes in that
        // same commit, the version this run sees is still the old chart's.
        // Taken for an append, the window's last bar went into the empty new
        // series alone -- a series of one bar, whose visible range ends at
        // its first, which read as a scroll to the oldest history.
        const freshChart = !drawn || drawn.generation !== seriesGenerationRef.current;
        // The bars before the last one already drawn are the same bars, so only the
        // last drawn bar (still forming) and anything after it need handing over.
        // Bars are replaced, never edited, so the check is by identity.
        let changedFrom = 0;
        if (!freshChart) {
            const known = drawn.candles;
            const limit = Math.min(known.length, sortedData.length);
            while (changedFrom < limit && known[changedFrom] === sortedData[changedFrom]) changedFrom++;
        }
        // At least one bar must be unchanged: a window of entirely new bars (another
        // pair) is not an append to the one bar that happened to be on screen.
        const appendOnly = !freshChart
            && sortedData.length >= drawn.candles.length
            && changedFrom >= Math.max(1, drawn.candles.length - 1);

        // A scroll-back page (C6): the held bars reappear unchanged as a suffix
        // of the new window, with only leading bars added. Checked by identity,
        // the same contract `prependCandles` already keeps for its caller.
        const prependedCount = (() => {
            if (freshChart) return 0;
            const diff = sortedData.length - drawn.candles.length;
            if (diff <= 0) return 0;
            for (let i = 0; i < drawn.candles.length; i++) {
                if (sortedData[diff + i] !== drawn.candles[i]) return 0;
            }
            return diff;
        })();

        // Another window (a different pair) has not been scrolled yet; a page
        // laid in front of this one, or the same window redrawn, has.
        if (!appendOnly && prependedCount === 0 && drawn?.candles[0]?.time !== sortedData[0]?.time) {
            scrolledRef.current = false;
        }

        const columnOf = (key: string) => key.split(':').at(-1) as string;
        const drawFull = () => {
            candlestickSeriesRef.current?.setData(sortedData.map(c => ({
                time: c.time as UTCTimestamp,
                open: c.open, high: c.high, low: c.low, close: c.close
            })) as CandlestickData[]);
            // Update all indicator series (main + sub)
            for (const [key, series] of allIndicatorSeriesRef.current) {
                const colName = columnOf(key);
                const lineData: LineData[] = sortedData
                    .filter(c => c.indicators && c.indicators[colName] !== undefined && c.indicators[colName] !== null)
                    .map(c => ({
                        time: c.time as UTCTimestamp,
                        value: c.indicators![colName]!
                    }));
                series.setData(lineData);
            }
        };
        const drawTail = () => {
            for (const c of sortedData.slice(changedFrom)) {
                candlestickSeriesRef.current?.update({
                    time: c.time as UTCTimestamp,
                    open: c.open, high: c.high, low: c.low, close: c.close,
                });
                for (const [key, series] of allIndicatorSeriesRef.current) {
                    const value = c.indicators?.[columnOf(key)];
                    if (value !== undefined && value !== null) series.update({ time: c.time as UTCTimestamp, value });
                }
            }
        };

        // Nothing new is an append of no bars: the series is left alone.
        if (appendOnly) {
            try { drawTail(); } catch { drawFull(); }
        } else {
            // Bar count is about to shift under the visible window by exactly
            // `prependedCount`; captured before the redraw moves everything.
            const rangeBeforePrepend = prependedCount > 0
                ? chartRef.current?.timeScale().getVisibleLogicalRange() ?? null
                : null;
            drawFull();
            if (prependedCount > 0 && rangeBeforePrepend && chartRef.current) {
                try {
                    chartRef.current.timeScale().setVisibleLogicalRange({
                        from: rangeBeforePrepend.from + prependedCount,
                        to: rangeBeforePrepend.to + prependedCount,
                    });
                } catch { /* noop: falls back to whatever the redraw left visible */ }
            }
        }
        drawnRef.current = { candles: sortedData, generation: seriesGenerationRef.current };

        // Preserve the user's zoom/scroll across pair or strategy switches.
        if (chartRef.current && lastFitVersionRef.current !== chartVersion) {
            lastFitVersionRef.current = chartVersion;
            const range = visibleLogicalRangeRef.current;
            if (range) {
                try { chartRef.current.timeScale().setVisibleLogicalRange(range); }
                catch { chartRef.current.timeScale().fitContent(); }
            } else {
                chartRef.current.timeScale().fitContent();
            }
        }

    }, [sortedData, chartVersion]);

    // Real-time Update (Live Kline from WS)
    useEffect(() => {
        if (!candlestickSeriesRef.current || !liveKline || sortedData.length === 0) return;
        // Only into a series the window has been drawn into: a live bar
        // written first into a rebuilt chart's empty series is the same
        // series of one bar the data effect above guards against. This runs
        // again once the window is drawn (`chartVersion`).
        if (drawnRef.current?.generation !== seriesGenerationRef.current) return;

        const lastCandle = sortedData[sortedData.length - 1];
        const previousCandle = sortedData.length >= 2 ? sortedData[sortedData.length - 2] : undefined;
        if (!shouldApplyLiveKline(liveKline, lastCandle, previousCandle)) return;

        try {
            candlestickSeriesRef.current.update({
                time: liveKline.time as UTCTimestamp,
                open: liveKline.open,
                high: liveKline.high,
                low: liveKline.low,
                close: liveKline.close,
            });
        } catch {
            // Ignore errors during pair transition
        }
    }, [liveKline, sortedData, chartVersion]);

    // Grid Orders (Price Lines)
    useEffect(() => {
        if (!candlestickSeriesRef.current) return;

        gridLinesRef.current.forEach(line => {
            candlestickSeriesRef.current?.removePriceLine(line);
        });
        gridLinesRef.current = [];

        if (gridOrders && gridOrders.length > 0) {
            gridOrders.forEach(order => {
                if (order.price === null) return;
                const line = candlestickSeriesRef.current?.createPriceLine({
                    price: order.price,
                    color: order.side === 'BUY' ? '#4caf50' : '#f44336',
                    lineWidth: 1,
                    lineStyle: 2,
                    axisLabelVisible: true,
                    title: `Grid ${order.level}`,
                });
                if (line) gridLinesRef.current.push(line);
            });
        }
    }, [gridOrders, chartVersion]);

    // Active Orders (Price Lines)
    useEffect(() => {
        if (!candlestickSeriesRef.current) return;

        activeOrderLinesRef.current.forEach(line => {
            candlestickSeriesRef.current?.removePriceLine(line);
        });
        activeOrderLinesRef.current = [];

        if (activeOrders && activeOrders.length > 0) {
            activeOrders.forEach(order => {
                if (order.price === null) return;
                const isSL = order.type.toUpperCase().includes('STOP');
                const isBuy = order.side.toUpperCase() === 'BUY';
                const color = isSL ? '#FF5252' : (isBuy ? '#2196F3' : '#FF9800');
                const title = isSL ? `SL: ${order.price}` : `${order.type} ${order.side}`;
                const line = candlestickSeriesRef.current?.createPriceLine({
                    price: order.price,
                    color,
                    lineWidth: 1,
                    lineStyle: isSL ? 2 : 3,
                    axisLabelVisible: true,
                    title,
                });
                if (line) activeOrderLinesRef.current.push(line);
            });
        }
    }, [activeOrders, chartVersion]);

    const guideKey = JSON.stringify(guideLines ?? []);
    useEffect(() => {
        if (!candlestickSeriesRef.current) return;
        guideLinesRef.current.forEach(line => candlestickSeriesRef.current?.removePriceLine(line));
        guideLinesRef.current = [];
        (JSON.parse(guideKey) as GuideLine[]).forEach(guide => {
            const line = candlestickSeriesRef.current?.createPriceLine({
                price: guide.price,
                color: guide.color,
                lineWidth: 1,
                lineStyle: guide.dotted ? 3 : 2,
                axisLabelVisible: true,
                title: guide.title,
            });
            if (line) guideLinesRef.current.push(line);
        });
    }, [guideKey, chartVersion]);

    // Position Lines (Avg, TP, SL)
    useEffect(() => {
        if (!candlestickSeriesRef.current) return;

        if (positionLineRef.current) {
            candlestickSeriesRef.current.removePriceLine(positionLineRef.current);
            positionLineRef.current = null;
        }
        if (tpLineRef.current) {
            candlestickSeriesRef.current.removePriceLine(tpLineRef.current);
            tpLineRef.current = null;
        }
        if (slLineRef.current) {
            candlestickSeriesRef.current.removePriceLine(slLineRef.current);
            slLineRef.current = null;
        }

        if (!position) return;

        const fmtPrice = (p: number) => p.toFixed(pricePrecision);

        positionLineRef.current = candlestickSeriesRef.current.createPriceLine({
            price: position.entry_price,
            color: '#2196F3',
            lineWidth: 2,
            lineStyle: 2,
            axisLabelVisible: true,
            title: `Avg: ${fmtPrice(position.entry_price)}`,
        });

        if (position.take_profit) {
            const tpPct = position.take_profit_percent;
            const tpLabel = tpPct != null
                ? `TP: ${fmtPrice(position.take_profit)} (${(tpPct * 100).toFixed(0)}% close)`
                : `TP: ${fmtPrice(position.take_profit)}`;

            tpLineRef.current = candlestickSeriesRef.current.createPriceLine({
                price: position.take_profit,
                color: '#00E676',
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: true,
                title: tpLabel,
            });
        }

        const hasExchangeSL = activeOrders?.some(o => o.type.toUpperCase().includes('STOP'));
        if (position.stop_loss && !hasExchangeSL) {
            slLineRef.current = candlestickSeriesRef.current.createPriceLine({
                price: position.stop_loss,
                color: '#FF5252',
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: true,
                title: `SL: ${fmtPrice(position.stop_loss)}`,
            });
        }
    }, [position, pricePrecision, chartVersion, activeOrders]);

    // Current Price Line — color based on PnL
    useEffect(() => {
        if (!candlestickSeriesRef.current || !currentPrice) return;

        let priceTitle = '';
        let priceColor = '#FF9800'; // Default orange (no position)

        if (position) {
            const isLong = position.side.toLowerCase() === 'long';
            const diff = (currentPrice - position.entry_price) / position.entry_price;
            const pnlPct = diff * 100 * (isLong ? 1 : -1) * position.leverage;
            const pnlValue = (currentPrice - position.entry_price) * position.amount * (isLong ? 1 : -1);
            priceTitle = `PnL: ${pnlValue >= 0 ? '+' : ''}${pnlValue.toFixed(2)} (${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%)`;
            priceColor = pnlValue >= 0 ? '#00E676' : '#FF5252';
        }

        if (currentPriceLineRef.current) {
            currentPriceLineRef.current.applyOptions({ price: currentPrice, title: priceTitle, color: priceColor });
        } else {
            currentPriceLineRef.current = candlestickSeriesRef.current.createPriceLine({
                price: currentPrice,
                color: priceColor,
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: true,
                title: priceTitle,
            });
        }
    }, [currentPrice, position, chartVersion]);


    // Memoize marker computation
    const markers = useMemo(() => {
        if (data.length === 0) return [];

        // Limit reference trades to most recent 200 to avoid performance issues with large datasets
        const REFERENCE_TRADE_LIMIT = 200;

        const sortedData = dedupeByTime(data);
        const result: SeriesMarker<UTCTimestamp>[] = [];
        const fmtP = (p: number) => p.toLocaleString(undefined, { minimumFractionDigits: pricePrecision, maximumFractionDigits: pricePrecision });

        const findCandleTime = (targetTime: number): UTCTimestamp | null => {
            let left = 0;
            let right = sortedData.length - 1;
            let idx = -1;

            while (left <= right) {
                const mid = Math.floor((left + right) / 2);
                const midTime = sortedData[mid].time as number;

                if (midTime === targetTime) {
                    return midTime as UTCTimestamp;
                } else if (midTime < targetTime) {
                    idx = mid;
                    left = mid + 1;
                } else {
                    right = mid - 1;
                }
            }

            if (idx === -1) return null;

            if (idx === sortedData.length - 1 && sortedData.length >= 2) {
                const lastTime = sortedData[idx].time as number;
                const prevTime = sortedData[idx - 1].time as number;
                const interval = lastTime - prevTime;
                if (targetTime >= lastTime + interval) {
                    return (lastTime + interval) as UTCTimestamp;
                }
            }

            return sortedData[idx].time as UTCTimestamp;
        };

        // Binance-style entry colors (side-based, muted tone)
        const LONG_COLOR = '#26a69a';
        const SHORT_COLOR = '#ef5350';
        const sideColor = (side: string) => side === 'LONG' ? LONG_COLOR : SHORT_COLOR;
        // Exit colors (PnL-based, brighter tone — visually distinct from entry)
        const PROFIT_COLOR = '#00e676';
        const LOSS_COLOR = '#ff5252';
        const pnlColor = (pnl: number) => pnl >= 0 ? PROFIT_COLOR : LOSS_COLOR;

        // 1. Trade History Markers (skip open position to avoid duplicate with section 2)
        if (trades && trades.length > 0) {
            trades.filter(trade => !(position && trade.is_open)).forEach(trade => {
                const entryTimeSeconds = new Date(trade.entry_time).getTime() / 1000;
                let exitTimeSeconds: number | null = null;
                const byOperator = trade.entry_origin === 'operator';
                const color = byOperator ? OPERATOR_COLOR : sideColor(trade.side);

                const snappedEntryTime = findCandleTime(entryTimeSeconds);
                if (snappedEntryTime) {
                    result.push({
                        time: snappedEntryTime,
                        position: trade.side === 'LONG' ? 'belowBar' : 'aboveBar',
                        color,
                        shape: trade.side === 'LONG' ? 'arrowUp' : 'arrowDown',
                        text: `${byOperator ? 'OP ' : ''}${trade.side === 'LONG' ? 'L' : 'S'} @${fmtP(trade.entry_price)}`,
                        size: 1,
                    });
                }

                if (trade.exit_time && trade.exit_price) {
                    exitTimeSeconds = new Date(trade.exit_time).getTime() / 1000;
                    const snappedExitTime = findCandleTime(exitTimeSeconds);
                    if (snappedExitTime) {
                        result.push({
                            time: snappedExitTime,
                            position: trade.side === 'LONG' ? 'aboveBar' : 'belowBar',
                            color: pnlColor(trade.pnl || 0),
                            shape: trade.side === 'LONG' ? 'arrowDown' : 'arrowUp',
                            text: `${trade.exit_origin === 'operator' ? 'OP ' : ''}${trade.pnl_pct?.toFixed(2)}% @${fmtP(trade.exit_price)}`,
                        });
                    }
                }

                // Partial Trades (ADD / REDUCE)
                if (trade.orders && trade.orders.length > 0) {
                    trade.orders.forEach(order => {
                if (order.price === null) return;
                        if (order.status !== 'FILLED') return;

                        const orderTimeSeconds = new Date(order.timestamp).getTime() / 1000;
                        if (Math.abs(orderTimeSeconds - entryTimeSeconds) < 5) return;
                        if (exitTimeSeconds && Math.abs(orderTimeSeconds - exitTimeSeconds) < 5) return;

                        const snappedOrderTime = findCandleTime(orderTimeSeconds);
                        if (!snappedOrderTime) return;

                        const isSameSide = order.side === trade.side;
                        const isLong = trade.side === 'LONG';

                        if (isSameSide) {
                            result.push({
                                time: snappedOrderTime, position: isLong ? 'belowBar' : 'aboveBar',
                                color: isLong ? '#4db6ac' : '#ef9a9a',
                                shape: isLong ? 'arrowUp' : 'arrowDown',
                                text: `Add @${fmtP(order.price)}`, size: 0.6,
                            });
                        } else {
                            result.push({
                                time: snappedOrderTime, position: isLong ? 'aboveBar' : 'belowBar',
                                color: '#FF9800',
                                shape: isLong ? 'arrowDown' : 'arrowUp',
                                text: `Reduce @${fmtP(order.price)}`, size: 0.6,
                            });
                        }
                    });
                }
            });
        }

        // 2. Open Position Markers
        if (position) {
            const isLong = position.side === 'LONG';
            const byOperator = position.entry_origin === 'operator';
            const color = byOperator ? OPERATOR_COLOR : sideColor(position.side);
            const entryTimeSeconds = new Date(position.entry_time).getTime() / 1000;

            const snappedEntryTime = findCandleTime(entryTimeSeconds);
            if (snappedEntryTime) {
                result.push({
                    time: snappedEntryTime,
                    position: isLong ? 'belowBar' : 'aboveBar',
                    color,
                    shape: isLong ? 'arrowUp' : 'arrowDown',
                    text: `${byOperator ? 'OP ' : ''}${isLong ? 'L' : 'S'} @${fmtP(position.entry_price)}`,
                    size: 1,
                });
            }

            if (position.orders && position.orders.length > 0) {
                position.orders.forEach(order => {
                if (order.price === null) return;
                    if (order.status !== 'FILLED') return;

                    const orderTimeSeconds = new Date(order.timestamp).getTime() / 1000;
                    if (Math.abs(orderTimeSeconds - entryTimeSeconds) < 5) return;

                    const snappedOrderTime = findCandleTime(orderTimeSeconds);
                    if (!snappedOrderTime) return;

                    const isSameSide = order.side === position.side;
                    if (isSameSide) {
                        result.push({
                            time: snappedOrderTime, position: isLong ? 'belowBar' : 'aboveBar',
                            color: isLong ? '#4db6ac' : '#ef9a9a',
                            shape: isLong ? 'arrowUp' : 'arrowDown',
                            text: `Add @${fmtP(order.price)}`, size: 0.6,
                        });
                    } else {
                        result.push({
                            time: snappedOrderTime, position: isLong ? 'aboveBar' : 'belowBar',
                            color: '#FF9800',
                            shape: isLong ? 'arrowDown' : 'arrowUp',
                            text: `Reduce @${fmtP(order.price)}`, size: 0.6,
                        });
                    }
                });
            }
        }

        // 3. Signal Markers from Candles
        data.forEach(candle => {
            if (!candle.signals) return;
            const time = candle.time as UTCTimestamp;

            if (candle.signals.enter_long) {
                result.push({ time, position: 'inBar', color: '#00E676', shape: 'circle', text: '\u25B2', size: 0 });
            }
            if (candle.signals.enter_short) {
                result.push({ time, position: 'inBar', color: '#00E676', shape: 'circle', text: '\u25BC', size: 0 });
            }
        });

        // 4. Reference Trade Markers (the reference backtest overlay)
        // Pastel colors for BT (lighter than live)
        const BT_LONG_COLOR = '#81c8be';
        const BT_SHORT_COLOR = '#f5a0a0';

        if (referenceMode !== 'none' && referenceTrades && referenceTrades.length > 0) {
            // diffOnly: build live trade entry times for matching detection
            const liveEntryTimes: { time: number; side: string }[] = [];
            const candleInterval = data.length >= 2 ? (data[1].time - data[0].time) : 3600;
            if (diffOnly && trades) {
                for (const t of trades) {
                    liveEntryTimes.push({ time: new Date(t.entry_time).getTime() / 1000, side: t.side });
                }
            }

            const recentRef = referenceTrades.slice(-REFERENCE_TRADE_LIMIT);
            recentRef.forEach(trade => {
                // diffOnly: skip ref trades that match a live trade (±1 candle, same side)
                if (diffOnly) {
                    const refEntryTime = new Date(trade.entry_date).getTime() / 1000;
                    const refSide = trade.side === 'LONG' ? 'LONG' : 'SHORT';
                    const hasMatch = liveEntryTimes.some(lt =>
                        lt.side === refSide && Math.abs(lt.time - refEntryTime) <= candleInterval
                    );
                    if (hasMatch) return;
                }
                const isLong = trade.side === 'LONG';
                const sideAbbr = isLong ? 'L' : 'S';

                // Entry: pastel side color. Exit: PnL-based pastel (profit=light green, loss=light red)
                const entryColor = isLong ? BT_LONG_COLOR : BT_SHORT_COLOR;
                const exitColor = trade.pnl >= 0 ? '#81c8be' : '#f5a0a0';
                const entryShape = isLong ? 'arrowUp' : 'arrowDown';
                const exitShape = isLong ? 'arrowDown' : 'arrowUp';
                const tag = 'BT';
                const size = 0.7;
                // Position: opposite of live markers to avoid overlap
                const entryPos = isLong ? 'aboveBar' : 'belowBar';
                const exitPos = isLong ? 'belowBar' : 'aboveBar';

                const entryTimeSeconds = new Date(trade.entry_date).getTime() / 1000;
                const snappedEntryTime = findCandleTime(entryTimeSeconds);
                if (snappedEntryTime) {
                    result.push({
                        time: snappedEntryTime,
                        position: entryPos,
                        color: entryColor,
                        shape: entryShape,
                        text: `${tag} ${sideAbbr} @${fmtP(trade.entry_price)}`,
                        size,
                    });
                }

                if (trade.exit_date && trade.exit_price) {
                    const exitTimeSeconds = new Date(trade.exit_date).getTime() / 1000;
                    const snappedExitTime = findCandleTime(exitTimeSeconds);
                    if (snappedExitTime) {
                        result.push({
                            time: snappedExitTime,
                            position: exitPos,
                            color: exitColor,
                            shape: exitShape,
                            text: `${trade.pnl_pct?.toFixed(2) ?? trade.pnl.toFixed(2)}% @${fmtP(trade.exit_price)}`,
                            size,
                        });
                    }
                }
            });
        }

        // 5. Memory/stored-file boundary: scrolled-in history has no indicators
        // (C6). Marks where that stops and analysed data (with indicators)
        // begins, so a bare stretch of candles on the left reads as "older
        // history", not as a broken chart.
        const historyBoundary = sortedData.find(
            c => c.indicators && Object.keys(c.indicators).length > 0
        );
        if (historyBoundary && historyBoundary !== sortedData[0]) {
            result.push({
                time: historyBoundary.time as UTCTimestamp,
                position: 'inBar',
                color: '#6b7280',
                shape: 'circle',
                text: 'history',
                size: 0.3,
            });
        }

        result.sort((a, b) => (a.time as number) - (b.time as number));
        return result;
    }, [data, trades, position, pricePrecision, referenceTrades, referenceMode, diffOnly]);

    // Build time → trade lookup for click detection
    const tradeByTime = useMemo(() => {
        const map = new Map<number, TradeHistory>();
        if (data.length === 0) return map;

        const sortedData = dedupeByTime(data);

        const snapToCandle = (targetTime: number): number | null => {
            let left = 0;
            let right = sortedData.length - 1;
            let idx = -1;
            while (left <= right) {
                const mid = Math.floor((left + right) / 2);
                const midTime = sortedData[mid].time as number;
                if (midTime === targetTime) return midTime;
                if (midTime < targetTime) { idx = mid; left = mid + 1; }
                else { right = mid - 1; }
            }
            if (idx === -1) return null;
            if (idx === sortedData.length - 1 && sortedData.length >= 2) {
                const lastTime = sortedData[idx].time as number;
                const prevTime = sortedData[idx - 1].time as number;
                const interval = lastTime - prevTime;
                if (targetTime >= lastTime + interval) return lastTime + interval;
            }
            return sortedData[idx].time as number;
        };

        if (trades) {
            for (const trade of trades) {
                const entrySnapped = snapToCandle(new Date(trade.entry_time).getTime() / 1000);
                if (entrySnapped != null) map.set(entrySnapped, trade);

                if (trade.exit_time) {
                    const exitSnapped = snapToCandle(new Date(trade.exit_time).getTime() / 1000);
                    if (exitSnapped != null) map.set(exitSnapped, trade);
                }

                if (trade.orders) {
                    for (const order of trade.orders) {
                        if (order.status !== 'FILLED') continue;
                        const orderSnapped = snapToCandle(new Date(order.timestamp).getTime() / 1000);
                        if (orderSnapped != null && !map.has(orderSnapped)) {
                            map.set(orderSnapped, trade);
                        }
                    }
                }
            }
        }

        if (position) {
            const posAsTrade: TradeHistory = {
                trade_id: null,
                pair: position.pair,
                side: position.side,
                type: 'OPEN',
                entry_price: position.entry_price,
                exit_price: null,
                amount: position.amount,
                entry_time: position.entry_time,
                exit_time: null,
                pnl: position.unrealized_pnl,
                pnl_pct: position.unrealized_pnl_pct,
                exit_reason: null,
                is_open: true,
                leverage: position.leverage,
                fees: 0,
                funding_fee: 0,
                total_costs: 0,
                net_pnl: position.unrealized_pnl,
                slippage: 0,
                orders: position.orders,
            };

            const entrySnapped = snapToCandle(new Date(position.entry_time).getTime() / 1000);
            if (entrySnapped != null) map.set(entrySnapped, posAsTrade);

            if (position.orders) {
                for (const order of position.orders) {
                    if (order.status !== 'FILLED') continue;
                    const orderSnapped = snapToCandle(new Date(order.timestamp).getTime() / 1000);
                    if (orderSnapped != null && !map.has(orderSnapped)) {
                        map.set(orderSnapped, posAsTrade);
                    }
                }
            }
        }

        return map;
    }, [data, trades, position]);
    tradeByTimeRef.current = tradeByTime;

    // Build time → ref trade lookup for click detection
    const refTradeByTime = useMemo(() => {
        const map = new Map<number, RiskReferenceTrade>();
        if (!referenceTrades || referenceTrades.length === 0 || data.length === 0) return map;
        const sortedData = dedupeByTime(data);
        const snapToCandle = (targetTime: number): number | null => {
            let left = 0, right = sortedData.length - 1, idx = -1;
            while (left <= right) {
                const mid = Math.floor((left + right) / 2);
                const midTime = sortedData[mid].time as number;
                if (midTime === targetTime) return midTime;
                if (midTime < targetTime) { idx = mid; left = mid + 1; }
                else { right = mid - 1; }
            }
            return idx === -1 ? null : sortedData[idx].time as number;
        };
        for (const trade of referenceTrades) {
            const entrySnapped = snapToCandle(new Date(trade.entry_date).getTime() / 1000);
            if (entrySnapped != null) map.set(entrySnapped, trade);
            if (trade.exit_date) {
                const exitSnapped = snapToCandle(new Date(trade.exit_date).getTime() / 1000);
                if (exitSnapped != null && !map.has(exitSnapped)) map.set(exitSnapped, trade);
            }
        }
        return map;
    }, [data, referenceTrades]);
    refTradeByTimeRef.current = refTradeByTime;

    // Apply markers to chart
    useEffect(() => {
        seriesMarkersRef.current?.setMarkers(markers);
    }, [markers, chartVersion]);

    return (
        <div className="w-full h-full flex flex-col">
            {/* Indicator Legend */}
            {hasIndicators && (
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-1.5 shrink-0 bg-gray-800/60 border-b border-gray-700/50">
                    {/* Toggle all */}
                    <label className="flex items-center gap-1.5 text-[11px] cursor-pointer mr-1">
                        <input type="checkbox" checked={allIndicatorsVisible} onChange={e => toggleAllIndicators(e.target.checked)}
                            className="w-3 h-3 rounded border-gray-600 bg-gray-700 accent-amber-500" />
                        <span className="text-gray-400">All</span>
                    </label>

                    {/* Main plot indicators */}
                    {chartConfig?.main_plot && Object.entries(chartConfig.main_plot).map(([name, config]) => {
                        if (typeof config !== 'object' || config === null) return null;
                        const key = `main:${name}`;
                        const isVisible = indicatorVisibility[key] !== false;
                        const color = resolveColor(config.color);
                        return (
                            <button key={key} onClick={() => toggleIndicator(key)}
                                className={`flex items-center gap-1.5 text-[11px] transition-colors ${isVisible ? 'text-gray-300 hover:text-white' : 'text-gray-600 line-through hover:text-gray-400'}`}>
                                <span className="w-3 h-0.5 rounded" style={{ backgroundColor: isVisible ? color : '#444' }} />
                                {name}
                            </button>
                        );
                    })}

                    {/* Sub plot groups */}
                    {chartConfig?.sub_plots && Object.entries(chartConfig.sub_plots).map(([groupName, group]) => {
                        if (typeof group !== 'object' || group === null) return null;
                        return (
                            <div key={groupName} className="flex items-center gap-1.5">
                                <span className="text-[10px] text-gray-500 font-medium uppercase">{groupName}:</span>
                                {Object.entries(group).map(([name, config]) => {
                                    if (typeof config !== 'object' || config === null) return null;
                                    const key = `sub:${groupName}:${name}`;
                                    const isVisible = indicatorVisibility[key] !== false;
                                    const color = resolveColor(config.color);
                                    return (
                                        <button key={key} onClick={() => toggleIndicator(key)}
                                            className={`flex items-center gap-1.5 text-[11px] transition-colors ${isVisible ? 'text-gray-300 hover:text-white' : 'text-gray-600 line-through hover:text-gray-400'}`}>
                                            <span className="w-3 h-0.5 rounded" style={{ backgroundColor: isVisible ? color : '#444' }} />
                                            {name}
                                        </button>
                                    );
                                })}
                            </div>
                        );
                    })}
                </div>
            )}

            {/* Main Chart */}
            <div ref={mainChartContainerRef} className="w-full flex-1 min-h-0" />

            {/* Sub Charts */}
            {subPlotGroups.map(groupName => (
                <div key={groupName}
                    ref={el => {
                        if (el) subChartContainersRef.current.set(groupName, el);
                        else subChartContainersRef.current.delete(groupName);
                    }}
                    className="w-full shrink-0 border-t border-gray-700/50"
                    style={{ height: 120 }} />
            ))}
        </div>
    );
};
