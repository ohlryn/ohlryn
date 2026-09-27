import { ReferenceSummary } from '../components/ReferenceSummary';
import { useState, useEffect, useRef, useCallback, useMemo, type ReactNode } from 'react';
import { useParams, Link } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { getPerformance, getRiskStatus, getCostReconcileStatus } from '../services/api';
import type { PerformanceData, PairPerformance, PeriodReturn, CumulativePnlPoint, RiskStatus, CostReconcileStatus } from '../types';
import { RefreshCw, TrendingUp, TrendingDown, BarChart3, Trophy, AlertTriangle, Clock, Wallet, ShieldAlert, ChevronDown, Filter, X } from 'lucide-react';
import { AreaSeries, createChart, ColorType, CrosshairMode, LineSeries } from 'lightweight-charts';
import type { IChartApi, ISeriesApi, SeriesType, UTCTimestamp } from 'lightweight-charts';
import { RiskBadge } from '../components/RiskBadge';
import { MddGauge } from '../components/MddGauge';
import { mddColorClass } from '../utils/riskFormat';
import { costColorClass, deriveCostSummary } from '../utils/cost';
import { periodReturnPcts } from '../utils/periodReturns';
import { getErrorMessage, isAbortError } from '../utils/errors';

type PeriodTab = 'daily' | 'weekly' | 'monthly' | 'yearly';
type PnlMode = 'net' | 'gross';

/** 기간 행의 표시용 PnL을 net/gross 모드에 맞춰 고른다 (Return% 분모 누적과 표시 값의 단일 출처). */
function displayedPeriodPnl(p: PeriodReturn, mode: PnlMode): number | null {
    const { netPnl } = deriveCostSummary({
        pnl: p.pnl, fees: p.fees, funding: p.funding_fee, totalCosts: p.total_costs, netPnl: p.net_pnl,
    });
    return mode === 'net' ? p.provisional_net_pnl ?? netPnl : p.pnl;
}
type SortField = keyof PairPerformance;
type SortDir = 'asc' | 'desc';

function computeDrawdownSeries(
    cumulativePnl: CumulativePnlPoint[],
    currentCapital: number,
): { time: number; value: number }[] {
    const sorted = [...cumulativePnl].sort((a, b) => a.time - b.time);
    const lastPnl = sorted.length > 0 ? sorted[sorted.length - 1].pnl : 0;
    const baseCapital = currentCapital - lastPnl;
    let peakEquity = baseCapital;
    return sorted.map(p => {
        const equity = baseCapital + p.pnl;
        if (equity > peakEquity) peakEquity = equity;
        const ddPct = peakEquity > 0 ? ((equity - peakEquity) / peakEquity) * 100 : 0;
        return { time: p.time, value: ddPct };
    });
}

const formatPnl = (value: number | null | undefined) => {
    if (value == null) return 'Unavailable';
    const v = value;
    const sign = v >= 0 ? '+' : '';
    return `${sign}${v.toFixed(2)}`;
};

const formatDuration = (minutes: number | null | undefined) => {
    const m = minutes ?? 0;
    if (m < 60) return `${m.toFixed(0)}m`;
    if (m < 1440) return `${(m / 60).toFixed(1)}h`;
    return `${(m / 1440).toFixed(1)}d`;
};

const pnlColor = (value: number | null | undefined) => value == null ? 'text-gray-500' : value >= 0 ? 'text-green-400' : 'text-red-400';
const safeFixed = (value: number | null | undefined, digits = 2) => value == null ? 'Unavailable' : value.toFixed(digits);
// Matches the Account Balance card's own formatting -- a bare `.toFixed()` on
// an equity-sized number reads as a different number system next to it.
const safeLocale = (value: number | null | undefined, digits = 2) =>
    value == null ? 'Unavailable' : value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
const partialCostScope = (unconfirmed: number | undefined, total: number) =>
    unconfirmed && unconfirmed > 0 ? `${unconfirmed}/${total} unconfirmed` : null;

export const Performance = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);

    const [data, setData] = useState<PerformanceData | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [periodTab, setPeriodTab] = useState<PeriodTab>('monthly');
    const [sortField, setSortField] = useState<SortField>('total_pnl');
    const [sortDir, setSortDir] = useState<SortDir>('desc');
    const [requestedPnlMode, setPnlMode] = useState<PnlMode>('net');
    const costsUnavailable = data?.provisional_net_pnl == null &&
        (data?.cost_availability === 'unavailable' || data?.total_fees === null);
    const pnlMode: PnlMode = costsUnavailable ? 'gross' : requestedPnlMode;
    const hasProvisionalNotice = data?.provisional_cost_source === 'stored_trade_and_confirmed_ledger'
        && data.provisional_net_pnl != null;
    const reconciliationBadgeLabel = (() => {
        const unconfirmed = data?.unconfirmed_cost_trade_count ?? 0;
        if (unconfirmed > 0) return `${unconfirmed} unconfirmed`;
        if (hasProvisionalNotice) return `${data?.stored_cost_trade_count ?? 0} provisional`;
        return 'Costs unavailable';
    })();
    const [riskStatuses, setRiskStatuses] = useState<RiskStatus[]>([]);
    const [selectedPairs, setSelectedPairs] = useState<string[]>([]);
    const [selectedStrategies, setSelectedStrategies] = useState<string[]>([]);
    const [openFilter, setOpenFilter] = useState<'pair' | 'strategy' | null>(null);
    const [showReconciliation, setShowReconciliation] = useState(false);
    const [reconcileStatus, setReconcileStatus] = useState<CostReconcileStatus | null>(null);

    const chartContainerRef = useRef<HTMLDivElement>(null);
    const chartRef = useRef<IChartApi | null>(null);
    const mddChartContainerRef = useRef<HTMLDivElement>(null);
    const mddChartRef = useRef<IChartApi | null>(null);
    const mainSeriesRef = useRef<ISeriesApi<SeriesType> | null>(null);
    const mddSeriesRef = useRef<ISeriesApi<SeriesType> | null>(null);
    const mainDataMap = useRef<Map<number, number>>(new Map());
    const mddDataMap = useRef<Map<number, number>>(new Map());
    const isSyncing = useRef(false);

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        setIsLoading(true);
        setError(null);
        try {
            const filters = {
                ...(selectedPairs.length > 0 ? { pairs: selectedPairs } : {}),
                ...(selectedStrategies.length > 0 ? { strategyIds: selectedStrategies } : {}),
            };
            const result = await getPerformance(connection, filters, signal);
            setData(result);
        } catch (err: unknown) {
            if (isAbortError(err)) return;
            setError(getErrorMessage(err, 'Failed to fetch performance data'));
        } finally {
            setIsLoading(false);
        }
    }, [connection, selectedPairs, selectedStrategies]);

    useEffect(() => {
        const controller = new AbortController();
        fetchData(controller.signal);
        return () => controller.abort();
    }, [fetchData]);

    const fetchReconcileStatus = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        try {
            const result = await getCostReconcileStatus(connection, signal);
            setReconcileStatus(result);
        } catch (err: unknown) {
            if (!isAbortError(err)) console.error(err);
        }
    }, [connection]);

    useEffect(() => {
        // Reset on every open (and on a connection switch while it's open) --
        // caching across connections would show one account's job health
        // mislabeled as another's after switching in the connection dropdown.
        setReconcileStatus(null);
        if (!showReconciliation) return;
        const controller = new AbortController();
        fetchReconcileStatus(controller.signal);
        return () => controller.abort();
    }, [showReconciliation, connection, fetchReconcileStatus]);

    useEffect(() => {
        if (!connection) return;
        const controller = new AbortController();
        let timeout: ReturnType<typeof setTimeout>;
        setRiskStatuses([]);
        const refresh = async () => {
            try {
                const statuses = await getRiskStatus(connection, controller.signal);
                if (!controller.signal.aborted) setRiskStatuses(statuses);
            } catch {
                if (!controller.signal.aborted) {
                    setRiskStatuses(previous => previous.map(status => ({
                        ...status, has_reference: false,
                        availability: { runtime: 'unavailable', reference: 'unavailable' },
                        reference_reason: 'reference-status-fetch-failed',
                    })));
                }
            } finally {
                if (!controller.signal.aborted) timeout = setTimeout(refresh, 30000);
            }
        };
        void refresh();
        return () => { controller.abort(); clearTimeout(timeout); };
    }, [connection]);

    const activePnlSeries = useMemo(() => {
        if (!data) return [];
        return pnlMode === 'net' ? (data.cumulative_pnl_provisional ?? data.cumulative_pnl) : data.cumulative_pnl_gross;
    }, [data, pnlMode]);

    // Cumulative PnL chart
    useEffect(() => {
        if (activePnlSeries.length === 0 || !chartContainerRef.current) return;

        const container = chartContainerRef.current;
        let chart: IChartApi | null = null;
        let resizeObserver: ResizeObserver | null = null;

        try {
            chart = createChart(container, {
                layout: {
                    background: { type: ColorType.Solid, color: '#161923' },
                    textColor: '#9ca3af',
                },
                grid: {
                    vertLines: { color: '#2a2f42' },
                    horzLines: { color: '#2a2f42' },
                },
                width: container.clientWidth,
                height: 300,
                timeScale: {
                    timeVisible: true,
                    secondsVisible: false,
                },
                crosshair: {
                    mode: CrosshairMode.Normal,
                },
                rightPriceScale: {
                    borderColor: '#2a2f42',
                },
            });

            const finalPnl = activePnlSeries[activePnlSeries.length - 1]?.pnl ?? 0;
            const lineColor = finalPnl >= 0 ? '#22c55e' : '#ef4444';

            const lineSeries = chart.addSeries(LineSeries, {
                color: lineColor,
                lineWidth: 2,
                priceLineVisible: false,
                lastValueVisible: true,
                crosshairMarkerVisible: true,
            });

            // Deduplicate and sort timestamps for lightweight-charts
            const sorted = [...activePnlSeries].sort((a, b) => a.time - b.time);
            const deduped: { time: UTCTimestamp; value: number }[] = [];
            const seenTimes = new Set<number>();
            const map = new Map<number, number>();
            for (const p of sorted) {
                let t = p.time;
                while (seenTimes.has(t)) t++;
                seenTimes.add(t);
                deduped.push({ time: t as UTCTimestamp, value: p.pnl });
                map.set(t, p.pnl);
            }
            lineSeries.setData(deduped);
            mainSeriesRef.current = lineSeries;
            mainDataMap.current = map;

            // Zero line
            lineSeries.createPriceLine({
                price: 0,
                color: '#4b5563',
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: false,
            });

            chart.timeScale().fitContent();
            chartRef.current = chart;

            resizeObserver = new ResizeObserver(entries => {
                if (entries.length === 0 || !entries[0].target) return;
                const newRect = entries[0].contentRect;
                chart?.applyOptions({ width: newRect.width });
            });
            resizeObserver.observe(container);
        } catch (err) {
            console.error('Failed to create cumulative PnL chart:', err);
        }

        return () => {
            resizeObserver?.disconnect();
            if (chartRef.current) {
                chartRef.current.remove();
                chartRef.current = null;
            } else {
                chart?.remove();
            }
            mainSeriesRef.current = null;
        };
    }, [activePnlSeries]);

    // Compute drawdown series
    const drawdownSeries = useMemo(() => {
        if (!data || data.initial_capital === null || activePnlSeries.length === 0) return [];
        if (data.initial_capital > 0) {
            const lastPnl = activePnlSeries[activePnlSeries.length - 1].pnl;
            return computeDrawdownSeries(activePnlSeries, data.initial_capital + lastPnl);
        }
        return computeDrawdownSeries(activePnlSeries, data.current_capital);
    }, [data, activePnlSeries]);

    // MDD chart
    useEffect(() => {
        if (drawdownSeries.length === 0 || !mddChartContainerRef.current) return;

        const container = mddChartContainerRef.current;
        let chart: IChartApi | null = null;
        let resizeObserver: ResizeObserver | null = null;

        try {
            chart = createChart(container, {
                layout: {
                    background: { type: ColorType.Solid, color: '#161923' },
                    textColor: '#9ca3af',
                },
                grid: {
                    vertLines: { color: '#2a2f42' },
                    horzLines: { color: '#2a2f42' },
                },
                width: container.clientWidth,
                height: 200,
                timeScale: {
                    timeVisible: true,
                    secondsVisible: false,
                },
                crosshair: {
                    mode: CrosshairMode.Normal,
                },
                rightPriceScale: {
                    borderColor: '#2a2f42',
                },
            });

            const areaSeries = chart.addSeries(AreaSeries, {
                topColor: 'rgba(239, 68, 68, 0.3)',
                bottomColor: 'rgba(239, 68, 68, 0.05)',
                lineColor: '#ef4444',
                lineWidth: 2,
                priceLineVisible: false,
                lastValueVisible: true,
                crosshairMarkerVisible: true,
            });

            // Deduplicate and sort timestamps
            const seenTimes = new Set<number>();
            const deduped: { time: UTCTimestamp; value: number }[] = [];
            const ddMap = new Map<number, number>();
            for (const p of drawdownSeries) {
                let t = p.time;
                while (seenTimes.has(t)) t++;
                seenTimes.add(t);
                deduped.push({ time: t as UTCTimestamp, value: p.value });
                ddMap.set(t, p.value);
            }
            areaSeries.setData(deduped);
            mddSeriesRef.current = areaSeries;
            mddDataMap.current = ddMap;

            // Zero line
            areaSeries.createPriceLine({
                price: 0,
                color: '#4b5563',
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: false,
            });

            chart.timeScale().fitContent();
            mddChartRef.current = chart;

            resizeObserver = new ResizeObserver(entries => {
                if (entries.length === 0 || !entries[0].target) return;
                const newRect = entries[0].contentRect;
                chart?.applyOptions({ width: newRect.width });
            });
            resizeObserver.observe(container);
        } catch (err) {
            console.error('Failed to create MDD chart:', err);
        }

        return () => {
            resizeObserver?.disconnect();
            if (mddChartRef.current) {
                mddChartRef.current.remove();
                mddChartRef.current = null;
            } else {
                chart?.remove();
            }
            mddSeriesRef.current = null;
        };
    }, [drawdownSeries]);

    // Sync crosshair & time scale between the two charts
    useEffect(() => {
        const main = chartRef.current;
        const mdd = mddChartRef.current;
        const mainSeries = mainSeriesRef.current;
        const mddSeries = mddSeriesRef.current;
        if (!main || !mdd || !mainSeries || !mddSeries) return;

        const syncMainToMdd = () => {
            if (isSyncing.current) return;
            isSyncing.current = true;
            const range = main.timeScale().getVisibleLogicalRange();
            if (range) mdd.timeScale().setVisibleLogicalRange(range);
            isSyncing.current = false;
        };
        const syncMddToMain = () => {
            if (isSyncing.current) return;
            isSyncing.current = true;
            const range = mdd.timeScale().getVisibleLogicalRange();
            if (range) main.timeScale().setVisibleLogicalRange(range);
            isSyncing.current = false;
        };

        main.timeScale().subscribeVisibleLogicalRangeChange(syncMainToMdd);
        mdd.timeScale().subscribeVisibleLogicalRangeChange(syncMddToMain);

        const chMain = (param: { time?: UTCTimestamp }) => {
            if (!param.time) { mdd.clearCrosshairPosition(); return; }
            const val = mddDataMap.current.get(param.time as number);
            if (val !== undefined) mdd.setCrosshairPosition(val, param.time, mddSeries);
        };
        const chMdd = (param: { time?: UTCTimestamp }) => {
            if (!param.time) { main.clearCrosshairPosition(); return; }
            const val = mainDataMap.current.get(param.time as number);
            if (val !== undefined) main.setCrosshairPosition(val, param.time, mainSeries);
        };

        main.subscribeCrosshairMove(chMain as never);
        mdd.subscribeCrosshairMove(chMdd as never);

        return () => {
            main.timeScale().unsubscribeVisibleLogicalRangeChange(syncMainToMdd);
            mdd.timeScale().unsubscribeVisibleLogicalRangeChange(syncMddToMain);
            main.unsubscribeCrosshairMove(chMain as never);
            mdd.unsubscribeCrosshairMove(chMdd as never);
        };
    }, [activePnlSeries, drawdownSeries]);

    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }

    // Sorted pair data
    const sortedPairs = data ? [...data.per_pair].sort((a, b) => {
        const aVal = a[sortField];
        const bVal = b[sortField];
        if (typeof aVal === 'string' && typeof bVal === 'string') {
            return sortDir === 'asc' ? aVal.localeCompare(bVal) : bVal.localeCompare(aVal);
        }
        const diff = (aVal as number) - (bVal as number);
        return sortDir === 'asc' ? diff : -diff;
    }) : [];

    const handleSort = (field: SortField) => {
        if (sortField === field) {
            setSortDir(d => d === 'asc' ? 'desc' : 'asc');
        } else {
            setSortField(field);
            setSortDir('desc');
        }
    };

    const SortIcon = ({ field }: { field: SortField }) => {
        if (sortField !== field) return <span className="text-gray-700 ml-0.5">{'\u2195'}</span>;
        return <span className="text-blue-400 ml-0.5">{sortDir === 'asc' ? '\u25B2' : '\u25BC'}</span>;
    };

    const periodData: PeriodReturn[] = data
        ? (periodTab === 'daily' ? data.daily_returns
            : periodTab === 'weekly' ? data.weekly_returns
                : periodTab === 'monthly' ? data.monthly_returns
                    : data.yearly_returns)
        : [];

    // Reverse for display (most recent first)
    const displayPeriodData = [...periodData].reverse();

    // 기간별 수익률(%) 정규화 기준 자본 — ROI 카드와 동일 산식 (미설정 시 current - net_pnl 추정)
    const periodEffectiveInitial = data
        ? (data.initial_capital === null ? null : data.initial_capital > 0 ? data.initial_capital : data.current_capital - (data.provisional_net_pnl ?? data.net_pnl ?? 0))
        : 0;

    // 기간별 Return%는 "기간초 자본"(초기자본 + 직전 기간까지 누적 실현 PnL) 대비로 정규화한다.
    // 모든 기간을 고정 초기자본으로 나누면 자본 성장 후 -100% 초과 왜곡이 생긴다.
    // periodData는 시간순(백엔드 sorted), pnlMode(net/gross)에 맞춰 누적 기준도 일치시킨다.
    // (early-return 이후라 useMemo 불가 — map 구성 비용이 작아 매 렌더 계산 허용.)
    const periodReturnMap = periodEffectiveInitial === null ? new Map<string, number>() : periodReturnPcts(
        periodData.flatMap(p => { const pnl = displayedPeriodPnl(p, pnlMode); return pnl === null ? [] : [{ period: p.period, pnl }]; }),
        periodEffectiveInitial,
    );

    return (
        <div className="min-h-screen bg-surface-base text-white">
            <div className="max-w-7xl mx-auto p-6 space-y-6">
                {/* Header */}
                <div className="flex items-center justify-between">
                    <div>
                        <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
                            <BarChart3 className="w-6 h-6 text-blue-400" />
                            Performance
                        </h1>
                        <p className="text-sm text-gray-500 mt-0.5">{connection.name} &middot; {connection.url}</p>
                    </div>
                    <div className="flex items-center gap-3">
                        {(hasProvisionalNotice || costsUnavailable) && (
                            <button
                                aria-expanded={showReconciliation}
                                onClick={() => setShowReconciliation(v => !v)}
                                className="flex items-center gap-1.5 px-2.5 py-1 text-xs rounded-lg border border-amber-500/30 bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 transition-all"
                            >
                                <AlertTriangle className="w-3.5 h-3.5" />
                                {reconciliationBadgeLabel}
                            </button>
                        )}
                        <div className="flex gap-1">
                            {(['net', 'gross'] as PnlMode[]).map(mode => (
                                <button
                                    key={mode}
                                    disabled={mode === "net" && costsUnavailable}
                                    onClick={() => setPnlMode(mode)}
                                    className={`px-3 py-1 text-xs rounded-md transition-all ${pnlMode === mode
                                        ? 'bg-blue-500/20 text-blue-400 border border-blue-500/30'
                                        : 'text-gray-500 hover:text-gray-300 border border-transparent hover:bg-surface-elevated'
                                        }`}
                                >
                                    {mode === 'net' ? 'Net (- Costs)' : 'Gross'}
                                </button>
                            ))}
                        </div>
                        <button
                            onClick={() => { fetchData(); if (showReconciliation) fetchReconcileStatus(); }}
                            disabled={isLoading}
                            className="p-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg transition-all hover:border-border-hover"
                        >
                            <RefreshCw className={`w-5 h-5 text-gray-400 ${isLoading ? 'animate-spin' : ''}`} />
                        </button>
                    </div>
                </div>

                {showReconciliation && data && (
                    <div className="bg-surface border border-amber-500/20 rounded-xl p-4 shadow-card space-y-3">
                        <div className="flex items-center justify-between">
                            <h2 className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Reconciliation Status</h2>
                            <Link to={`/capital/${connection.id}`} className="text-xs text-blue-400 hover:text-blue-300">
                                Manage cash flow &rarr;
                            </Link>
                        </div>
                        <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-3 text-xs">
                            <div>
                                <div className="text-gray-500 mb-1">Last success</div>
                                <div className="text-gray-200 font-mono">
                                    {reconcileStatus?.last_success ? reconcileStatus.last_success.slice(0, 16).replace('T', ' ') : reconcileStatus ? 'never' : '…'}
                                </div>
                            </div>
                            <div>
                                <div className="text-gray-500 mb-1">Pending</div>
                                <div className="text-yellow-400 font-mono">{reconcileStatus?.pending_reconciles ?? '…'}</div>
                            </div>
                            <div>
                                <div className="text-gray-500 mb-1">Failed</div>
                                <div className="text-red-400 font-mono">{reconcileStatus?.failure_count ?? '…'}</div>
                            </div>
                            <div>
                                <div className="text-gray-500 mb-1">Unavailable</div>
                                <div className="text-gray-400 font-mono">{reconcileStatus?.unavailable_reconciles ?? '…'}</div>
                            </div>
                            <div>
                                <div className="text-gray-500 mb-1">Unmatched events</div>
                                <div className="text-gray-400 font-mono">{reconcileStatus?.unmatched_events ?? '…'}</div>
                            </div>
                            <div>
                                <div className="text-gray-500 mb-1">Orphan funding</div>
                                <div className="text-gray-400 font-mono">{reconcileStatus?.orphan_funding_events ?? '…'}</div>
                            </div>
                        </div>
                        {data.per_pair.some(p => (p.unconfirmed_cost_trade_count ?? 0) > 0) && (
                            <div>
                                <div className="text-gray-500 text-xs mb-1.5">Unconfirmed trades by pair</div>
                                <div className="flex flex-wrap gap-2">
                                    {data.per_pair.filter(p => (p.unconfirmed_cost_trade_count ?? 0) > 0).map(p => (
                                        <span key={p.pair} className="text-xs bg-surface-elevated border border-border-subtle rounded-lg px-2 py-1 text-gray-300">
                                            {p.pair}: <span className="text-amber-400">{p.unconfirmed_cost_trade_count}</span>/{p.trade_count}
                                        </span>
                                    ))}
                                </div>
                            </div>
                        )}
                        <p className="text-[11px] text-gray-600">
                            Pending/failed reconciliation resolves in the background as the exchange confirms costs; unavailable means the connector does not support it.
                        </p>
                    </div>
                )}

                {data && (
                    <div className="sticky top-0 z-20 bg-surface/95 backdrop-blur border border-border-subtle rounded-xl px-4 py-3 shadow-card">
                        <div className="flex flex-col gap-3 lg:flex-row lg:items-center">
                            <div className="flex min-w-0 items-center gap-2 lg:mr-auto">
                                <div className="rounded-lg border border-blue-500/20 bg-blue-500/10 p-2 text-blue-400">
                                    <Filter className="h-4 w-4" />
                                </div>
                                <div>
                                    <div className="text-xs font-semibold text-gray-300">Realized Performance</div>
                                    <div className="text-[11px] text-gray-500 mt-0.5">
                                        {selectedPairs.length === 0 && selectedStrategies.length === 0
                                            ? 'All closed trades'
                                            : `${selectedPairs.length || 'All'} pairs · ${selectedStrategies.length || 'All'} strategies`}
                                        {isLoading && data ? ' · Updating…' : ''}
                                    </div>
                                </div>
                            </div>
                            <div className="flex flex-wrap items-center gap-2">
                                <MultiSelectFilter
                                    ariaLabel="Pair filter"
                                    allLabel="All pairs"
                                    countLabel="pairs"
                                    options={data.available_pairs ?? []}
                                    selected={selectedPairs}
                                    isOpen={openFilter === 'pair'}
                                    onToggleOpen={() => setOpenFilter(current => current === 'pair' ? null : 'pair')}
                                    onToggle={value => setSelectedPairs(current => current.includes(value)
                                        ? current.filter(item => item !== value)
                                        : [...current, value])}
                                />
                                <MultiSelectFilter
                                    ariaLabel="Strategy filter"
                                    allLabel="All strategies"
                                    countLabel="strategies"
                                    options={data.available_strategies ?? []}
                                    selected={selectedStrategies}
                                    isOpen={openFilter === 'strategy'}
                                    onToggleOpen={() => setOpenFilter(current => current === 'strategy' ? null : 'strategy')}
                                    onToggle={value => setSelectedStrategies(current => current.includes(value)
                                        ? current.filter(item => item !== value)
                                        : [...current, value])}
                                />
                                {(selectedPairs.length > 0 || selectedStrategies.length > 0) && (
                                    <button
                                        type="button"
                                        aria-label="Clear filters"
                                        onClick={() => {
                                            setSelectedPairs([]);
                                            setSelectedStrategies([]);
                                            setOpenFilter(null);
                                        }}
                                        className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-2 text-xs text-gray-400 transition-colors hover:bg-surface-elevated hover:text-gray-200"
                                    >
                                        <X className="h-3.5 w-3.5" />
                                        Clear
                                    </button>
                                )}
                            </div>
                        </div>
                        {(selectedPairs.length > 0 || selectedStrategies.length > 0) && (
                            <div className="mt-3 flex flex-wrap gap-1.5 border-t border-border-subtle pt-3">
                                {selectedPairs.map(pair => (
                                    <FilterChip key={`pair-${pair}`} label={pair} onRemove={() => setSelectedPairs(current => current.filter(item => item !== pair))} />
                                ))}
                                {selectedStrategies.map(strategy => (
                                    <FilterChip key={`strategy-${strategy}`} label={strategy} onRemove={() => setSelectedStrategies(current => current.filter(item => item !== strategy))} />
                                ))}
                            </div>
                        )}
                    </div>
                )}

                {error && (
                    <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 text-red-400 text-sm">
                        {error}
                    </div>
                )}

                {isLoading && !data && (
                    <div className="text-center text-gray-500 py-20">Loading performance data...</div>
                )}

                {data && (
                    <>
                        {/* Account Balance */}
                        {data.account_balance && (
                            <div className="bg-surface border border-border-subtle rounded-xl p-5 shadow-card">
                                <div className="flex items-center gap-2 mb-4">
                                    <Wallet className="w-5 h-5 text-blue-400" />
                                    <h2 className="text-sm font-semibold text-gray-300">Account Balance</h2>
                                    <span className="text-[10px] text-blue-400/80 ml-auto">Account-wide · unaffected by filters</span>
                                    <span className="text-[10px] text-gray-600">USDT</span>
                                </div>
                                <div className="grid grid-cols-2 md:grid-cols-6 gap-4">
                                    <div>
                                        <div className="text-[11px] text-gray-500 mb-1">Total Equity</div>
                                        <div className="text-xl font-bold font-mono text-white">
                                            {data.account_balance.total_equity.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                        </div>
                                    </div>
                                    <div>
                                        <div className="text-[11px] text-gray-500 mb-1">Wallet Balance</div>
                                        <div className="text-xl font-bold font-mono text-gray-200">
                                            {data.account_balance.wallet_balance.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                        </div>
                                    </div>
                                    <div>
                                        <div className="text-[11px] text-gray-500 mb-1">Available</div>
                                        <div className="text-xl font-bold font-mono text-green-400">
                                            {data.account_balance.free.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                        </div>
                                    </div>
                                    <div>
                                        <div className="text-[11px] text-gray-500 mb-1">In Use (Margin)</div>
                                        <div className="text-xl font-bold font-mono text-yellow-400">
                                            {data.account_balance.used.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                        </div>
                                    </div>
                                    <div>
                                        <div className="text-[11px] text-gray-500 mb-1">Unrealized PnL</div>
                                        <div className={`text-xl font-bold font-mono ${pnlColor(data.account_balance.unrealized_pnl)}`}>
                                            {formatPnl(data.account_balance.unrealized_pnl)}
                                        </div>
                                    </div>
                                    {data.ath_capital != null && data.ath_drawdown_pct != null && (
                                        <div data-testid="ath-card">
                                            <div className="text-[11px] text-gray-500 mb-1">ATH Drawdown</div>
                                            <div className="text-xl font-bold font-mono text-white">
                                                {data.ath_capital.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                            </div>
                                            <div className={`text-xs font-mono mt-0.5 ${
                                                data.ath_drawdown_pct === 0
                                                    ? 'text-green-400'
                                                    : data.ath_drawdown_pct <= -5
                                                        ? 'text-red-400'
                                                        : 'text-yellow-400'
                                            }`}>
                                                {data.ath_drawdown_pct.toFixed(2)}%
                                            </div>
                                        </div>
                                    )}
                                </div>
                            </div>
                        )}

                        {/* Risk Status — 하나의 섹션에 전략별 컴팩트 나열 */}
                        {riskStatuses.length > 0 && (
                            <section className="bg-surface border border-border-subtle rounded-xl p-4 space-y-3">
                                <h2 className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Reference Backtests</h2>
                                {riskStatuses.map(status => <ReferenceSummary key={status.strategy_id} status={status} />)}
                            </section>
                        )}
                        {riskStatuses.some(rs => rs.enabled === true) && (
                            <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
                                <div className="flex items-center gap-2 mb-3">
                                    <ShieldAlert className="w-4 h-4 text-blue-400" />
                                    <h2 className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Circuit Breaker</h2>
                                    <span className="text-[10px] text-blue-400/80 ml-auto">Account-wide · unaffected by filters</span>
                                </div>
                                <div className="space-y-3">
                                    {riskStatuses.filter(rs => rs.enabled === true).map(rs => {
                                        const missedPnl = rs.missed_trades?.reduce((sum, t) => sum + t.pnl, 0) ?? null;
                                        return (
                                            <div key={rs.strategy_id}>
                                                {/* Strategy header: name + badge + MDD + ref */}
                                                <div className="flex items-center gap-2 mb-1">
                                                    <span className="text-[11px] text-gray-400 font-mono">{rs.strategy_id}</span>
                                                    {rs.enabled && <RiskBadge status={rs} size="sm" />}
                                                    <span className={`text-sm font-bold font-mono ${mddColorClass(rs.state)}`}>
                                                        {rs.drawdown_pct === null ? 'Unavailable' : `${rs.drawdown_pct.toFixed(1)}%`}
                                                    </span>

                                                </div>
                                                {/* Compact gauge */}
                                                <MddGauge
                                                    currentMdd={rs.drawdown_pct}
                                                    defensiveTrigger={rs.defensive_trigger_pct ?? null}
                                                    cbTrigger={rs.cb_trigger_pct ?? null}
                                                />
                                                {/* Missed PnL (blocked only) */}
                                                {rs.state === 'blocked' && (rs.missed_trade_count ?? 0) > 0 && (
                                                    <div className="mt-1.5 text-red-400 text-[10px]">
                                                        🛑 {rs.missed_trade_count} missed{missedPnl !== null && missedPnl !== 0 && ` — ${missedPnl < 0 ? 'saved' : 'missed'} ${Math.abs(missedPnl).toFixed(2)}`}
                                                    </div>
                                                )}
                                            </div>
                                        );
                                    })}
                                </div>
                            </div>
                        )}

                        {data.account_capital && (
                            <Link
                                to={`/capital/${connection.id}`}
                                className="flex items-center justify-between bg-surface border border-border-subtle rounded-xl p-4 shadow-card hover:border-border-hover transition-all group"
                            >
                                <div className="flex items-center gap-2 text-sm text-gray-300">
                                    <Wallet className="w-4 h-4 text-blue-400" />
                                    Account equity {safeLocale(data.account_capital.current_equity)}
                                    {data.account_capital.metrics.profit_on_baseline_pct != null && (
                                        <span className={pnlColor(data.account_capital.metrics.profit_on_baseline_pct)}>
                                            ({safeFixed(data.account_capital.metrics.profit_on_baseline_pct)}%)
                                        </span>
                                    )}
                                </div>
                                <span className="text-xs text-blue-400 group-hover:text-blue-300">
                                    Account return, drawdown &amp; cash flow &rarr;
                                </span>
                            </Link>
                        )}

                        {/* Summary Cards */}
                        <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-8 gap-4">
                            {(() => {
                                const { funding: totalFundingFee, totalCosts, netPnl } = deriveCostSummary({
                                    pnl: data.total_pnl,
                                    fees: data.total_fees,
                                    funding: data.total_funding_fee,
                                    totalCosts: data.total_costs,
                                    netPnl: data.net_pnl,
                                });
                                const displayPnl = pnlMode === 'net' ? data.provisional_net_pnl ?? netPnl : data.total_pnl;
                                const shownCosts = data.provisional_total_costs ?? totalCosts;
                                return (
                                    <>
                                        <SummaryCard
                                            label="Total PnL"
                                            value={formatPnl(displayPnl)}
                                            valueClass={pnlColor(displayPnl)}
                                            icon={(displayPnl ?? 0) >= 0 ? <TrendingUp className="w-4 h-4" /> : <TrendingDown className="w-4 h-4" />}
                                            sub={pnlMode === 'net' ? `Costs: ${safeFixed(shownCosts)}` : `Net: ${formatPnl(data.provisional_net_pnl ?? netPnl)}`}
                                        />
                                        <SummaryCard
                                            label="Costs"
                                            value={safeFixed(shownCosts)}
                                            valueClass={costColorClass(shownCosts)}
                                            icon={<Wallet className="w-4 h-4" />}
                                            sub={data.provisional_cost_source === 'stored_trade_and_confirmed_ledger' || partialCostScope(data.unconfirmed_cost_trade_count, data.trade_count)
                                                ? data.provisional_total_costs !== undefined
                                                    ? `Comm ${safeFixed(data.provisional_total_fees)} / Fund ${safeFixed(data.provisional_total_funding_fee)} · Confirmed ${safeFixed(totalCosts)}${partialCostScope(data.unconfirmed_cost_trade_count, data.trade_count) ? ` · ${partialCostScope(data.unconfirmed_cost_trade_count, data.trade_count)}` : ''}`
                                                    : `Comm ${safeFixed(data.total_fees)} / Fund ${safeFixed(totalFundingFee)} · Confirmed · ${partialCostScope(data.unconfirmed_cost_trade_count, data.trade_count)}`
                                                : `Comm ${safeFixed(data.total_fees)} / Fund ${safeFixed(totalFundingFee)}`}
                                        />
                                    </>
                                );
                            })()}
                            <SummaryCard
                                label="Unrealized PnL"
                                value={formatPnl(data.total_unrealized_pnl)}
                                valueClass={pnlColor(data.total_unrealized_pnl)}
                                icon={data.total_unrealized_pnl >= 0 ? <TrendingUp className="w-4 h-4" /> : <TrendingDown className="w-4 h-4" />}
                            />
                            {(() => {
                                const { netPnl } = deriveCostSummary({
                                    pnl: data.total_pnl,
                                    fees: data.total_fees,
                                    funding: data.total_funding_fee,
                                    totalCosts: data.total_costs,
                                    netPnl: data.net_pnl,
                                });
                                const displayNet = data.provisional_net_pnl ?? netPnl;
                                const effectiveInitial = data.initial_capital === null ? null : data.initial_capital > 0 ? data.initial_capital : displayNet === null ? null : (data.current_capital - displayNet);
                                const roiValue = pnlMode === 'net'
                                    ? (data.provisional_net_pnl != null && effectiveInitial != null && effectiveInitial > 0 ? data.provisional_net_pnl / effectiveInitial * 100 : data.roi_pct)
                                    : (effectiveInitial !== null && effectiveInitial > 0 ? (data.total_pnl / effectiveInitial * 100) : null);
                                const roiRounded = roiValue != null ? Math.round(roiValue * 100) / 100 : null;
                                return (
                                    <SummaryCard
                                        label="ROI"
                                        value={roiRounded != null ? `${roiRounded >= 0 ? '+' : ''}${safeFixed(roiRounded)}%` : 'N/A'}
                                        valueClass={roiRounded != null ? pnlColor(roiRounded) : 'text-gray-500'}
                                        icon={<BarChart3 className="w-4 h-4" />}
                                        sub={data.initial_capital !== null && data.initial_capital > 0 ? `Capital: ${safeFixed(data.initial_capital, 0)}` : undefined}
                                    />
                                );
                            })()}
                            <SummaryCard
                                label="Win Rate"
                                value={`${safeFixed(data.win_rate, 1)}%`}
                                valueClass={(data.win_rate ?? 0) >= 50 ? 'text-green-400' : 'text-yellow-400'}
                                icon={<Trophy className="w-4 h-4" />}
                                sub={`${data.win_count}W / ${data.loss_count}L (${data.trade_count})`}
                            />
                            <SummaryCard
                                label="Profit Factor"
                                value={safeFixed(data.profit_factor)}
                                valueClass={(data.profit_factor ?? 0) >= 1 ? 'text-green-400' : 'text-red-400'}
                                icon={<BarChart3 className="w-4 h-4" />}
                                sub={`Avg: ${safeFixed(data.avg_return_pct)}%`}
                            />
                            <SummaryCard
                                label="Max Consec. Losses"
                                value={String(data.max_consecutive_losses)}
                                valueClass={(data.max_consecutive_losses ?? 0) <= 3 ? 'text-green-400' : (data.max_consecutive_losses ?? 0) <= 6 ? 'text-yellow-400' : 'text-red-400'}
                                icon={<AlertTriangle className="w-4 h-4" />}
                                sub={`Avg dur: ${formatDuration(data.avg_duration_minutes)}`}
                            />
                            {(() => {
                                const currentDd = drawdownSeries.length > 0 ? drawdownSeries[drawdownSeries.length - 1].value : 0;
                                const peakMdd = drawdownSeries.length > 0 ? Math.min(...drawdownSeries.map(p => p.value)) : 0;
                                const ddFormatted = currentDd === 0 ? '0.00%' : `${currentDd.toFixed(2)}%`;
                                return (
                                    <SummaryCard
                                        label="Current Drawdown"
                                        value={data.initial_capital === null ? 'N/A' : ddFormatted}
                                        valueClass={data.initial_capital === null ? 'text-gray-400' : currentDd === 0 ? 'text-green-400' : 'text-red-400'}
                                        icon={<TrendingDown className="w-4 h-4" />}
                                        sub={data.initial_capital === null ? 'Peak MDD: N/A' : `Peak MDD: ${peakMdd.toFixed(2)}%`}
                                    />
                                );
                            })()}
                        </div>

                        {/* Cumulative PnL Chart */}
                        {activePnlSeries.length > 0 && (
                            <div className="bg-surface border border-border-subtle rounded-xl overflow-hidden shadow-card">
                                <div className="px-5 py-3 border-b border-border-subtle">
                                    <h2 className="text-sm font-semibold text-gray-300">Cumulative PnL</h2>
                                </div>
                                <div ref={chartContainerRef} className="w-full h-[300px]" />
                            </div>
                        )}

                        {/* MDD Chart */}
                        {drawdownSeries.length > 0 && (
                            <div className="bg-surface border border-border-subtle rounded-xl overflow-hidden shadow-card">
                                <div className="px-5 py-3 border-b border-border-subtle flex items-center gap-3">
                                    <h2 className="text-sm font-semibold text-gray-300">Drawdown from Peak (%)</h2>
                                    <span className="text-xs text-red-400 font-mono">
                                        Current: {drawdownSeries[drawdownSeries.length - 1].value.toFixed(2)}%
                                    </span>
                                    <span className="text-xs text-gray-500 font-mono">
                                        Max MDD: {Math.min(...drawdownSeries.map(p => p.value)).toFixed(2)}%
                                    </span>
                                </div>
                                <div ref={mddChartContainerRef} className="w-full h-[200px]" />
                            </div>
                        )}

                        {/* Per-Pair Performance Table */}
                        <div className="bg-surface border border-border-subtle rounded-xl overflow-hidden shadow-card">
                            <div className="px-5 py-3 border-b border-border-subtle">
                                <h2 className="text-sm font-semibold text-gray-300">Performance by Pair</h2>
                            </div>
                            <div className="overflow-x-auto">
                                <table className="w-full text-sm">
                                    <thead>
                                        <tr className="border-b border-border-subtle text-gray-500 text-xs">
                                            <Th field="pair" label="Pair" onSort={handleSort} sortIcon={<SortIcon field="pair" />} />
                                            <Th field="total_pnl" label="PnL" onSort={handleSort} sortIcon={<SortIcon field="total_pnl" />} align="right" />
                                            <Th field="total_costs" label="Costs" onSort={handleSort} sortIcon={<SortIcon field="total_costs" />} align="right" />
                                            <Th field="trade_count" label="Trades" onSort={handleSort} sortIcon={<SortIcon field="trade_count" />} align="right" />
                                            <Th field="win_rate" label="Win%" onSort={handleSort} sortIcon={<SortIcon field="win_rate" />} align="right" />
                                            <Th field="profit_factor" label="Profit Factor" onSort={handleSort} sortIcon={<SortIcon field="profit_factor" />} align="right" />
                                            <Th field="avg_return_pct" label="Avg Ret%" onSort={handleSort} sortIcon={<SortIcon field="avg_return_pct" />} align="right" />
                                            <Th field="best_trade_pnl" label="Best" onSort={handleSort} sortIcon={<SortIcon field="best_trade_pnl" />} align="right" />
                                            <Th field="worst_trade_pnl" label="Worst" onSort={handleSort} sortIcon={<SortIcon field="worst_trade_pnl" />} align="right" />
                                            <Th field="max_consecutive_losses" label="Max Consec. Loss" onSort={handleSort} sortIcon={<SortIcon field="max_consecutive_losses" />} align="right" />
                                            <Th field="long_count" label="L/S" onSort={handleSort} sortIcon={<SortIcon field="long_count" />} align="right" />
                                            <Th field="avg_duration_minutes" label="Avg Dur" onSort={handleSort} sortIcon={<SortIcon field="avg_duration_minutes" />} align="right" />
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {sortedPairs.map(p => (
                                            <tr key={p.pair} className="border-b border-border-subtle table-row-hover">
                                                {(() => {
                                                    const { funding: totalFundingFee, totalCosts, netPnl } = deriveCostSummary({
                                                        pnl: p.total_pnl,
                                                        fees: p.total_fees,
                                                        funding: p.total_funding_fee,
                                                        totalCosts: p.total_costs,
                                                        netPnl: p.net_pnl,
                                                    });
                                                    const pnl = pnlMode === 'net' ? p.provisional_net_pnl ?? netPnl : p.total_pnl;
                                                    const shownCosts = p.provisional_total_costs ?? totalCosts;
                                                    return (<>
                                                        <td className="px-4 py-2.5 font-medium text-gray-200">{p.pair}</td>
                                                        <td className={`px-4 py-2.5 text-right font-mono ${pnlColor(pnl)}`}>{formatPnl(pnl)}</td>
                                                        <td className="px-4 py-2.5 text-right font-mono text-gray-500">
                                                            {safeFixed(shownCosts)}
                                                            <span className="block text-[10px] text-gray-600">F {safeFixed(p.provisional_total_funding_fee ?? totalFundingFee)}</span>
                                                            {(p.provisional_cost_source === 'stored_trade_and_confirmed_ledger' || partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count)) &&
                                                                <span className="block text-[10px] text-amber-400">{p.provisional_total_costs !== undefined ? `Confirmed ${safeFixed(totalCosts)}` : 'Confirmed'}{partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count) ? ` · ${partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count)}` : ''}</span>}
                                                        </td>
                                                    </>);
                                                })()}
                                                <td className="px-4 py-2.5 text-right text-gray-400">{p.trade_count}</td>
                                                <td className={`px-4 py-2.5 text-right ${(p.win_rate ?? 0) >= 50 ? 'text-green-400' : 'text-yellow-400'}`}>{safeFixed(p.win_rate, 1)}%</td>
                                                <td className={`px-4 py-2.5 text-right ${(p.profit_factor ?? 0) >= 1 ? 'text-green-400' : 'text-red-400'}`}>{safeFixed(p.profit_factor)}</td>
                                                <td className={`px-4 py-2.5 text-right font-mono ${pnlColor(p.avg_return_pct)}`}>{safeFixed(p.avg_return_pct)}%</td>
                                                <td className="px-4 py-2.5 text-right font-mono text-green-400">{formatPnl(p.best_trade_pnl)}</td>
                                                <td className="px-4 py-2.5 text-right font-mono text-red-400">{formatPnl(p.worst_trade_pnl)}</td>
                                                <td className="px-4 py-2.5 text-right text-gray-400">{p.max_consecutive_losses}</td>
                                                <td className="px-4 py-2.5 text-right text-gray-400">{p.long_count}/{p.short_count}</td>
                                                <td className="px-4 py-2.5 text-right text-gray-400">{formatDuration(p.avg_duration_minutes)}</td>
                                            </tr>
                                        ))}
                                        {sortedPairs.length === 0 && (
                                            <tr><td colSpan={12} className="px-4 py-8 text-center text-gray-600">No trade data</td></tr>
                                        )}
                                    </tbody>
                                </table>
                            </div>
                        </div>

                        {/* Period Returns */}
                        <div className="bg-surface border border-border-subtle rounded-xl overflow-hidden shadow-card">
                            <div className="px-5 py-3 border-b border-border-subtle flex items-center justify-between">
                                <h2 className="text-sm font-semibold text-gray-300 flex items-center gap-2">
                                    <Clock className="w-4 h-4 text-gray-500" />
                                    Period Returns
                                </h2>
                                <div className="flex gap-1">
                                    {(['daily', 'weekly', 'monthly', 'yearly'] as PeriodTab[]).map(tab => (
                                        <button
                                            key={tab}
                                            onClick={() => setPeriodTab(tab)}
                                            className={`px-3 py-1 text-xs rounded-md transition-all ${periodTab === tab
                                                ? 'bg-blue-500/20 text-blue-400 border border-blue-500/30'
                                                : 'text-gray-500 hover:text-gray-300 border border-transparent hover:bg-surface-elevated'
                                                }`}
                                        >
                                            {tab.charAt(0).toUpperCase() + tab.slice(1)}
                                        </button>
                                    ))}
                                </div>
                            </div>
                            <div className="overflow-x-auto max-h-[400px] overflow-y-auto">
                                <table className="w-full text-sm">
                                    <thead className="sticky top-0 bg-surface z-10">
                                        <tr className="border-b border-border-subtle text-gray-500 text-xs">
                                            <th className="px-4 py-2 text-left font-medium">Period</th>
                                            <th className="px-4 py-2 text-right font-medium">PnL</th>
                                            <th className="px-4 py-2 text-right font-medium">Return</th>
                                            <th className="px-4 py-2 text-right font-medium">Fees</th>
                                            <th className="px-4 py-2 text-right font-medium">Funding</th>
                                            <th className="px-4 py-2 text-right font-medium">Trades</th>
                                            <th className="px-4 py-2 text-right font-medium">Win Rate</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {displayPeriodData.map(p => (
                                            <tr key={p.period} className="border-b border-border-subtle table-row-hover">
                                                {(() => {
                                                    const pnl = displayedPeriodPnl(p, pnlMode);
                                                    const returnPct = periodReturnMap.get(p.period) ?? null;
                                                    return (<>
                                                        <td className="px-4 py-2 text-gray-300 font-mono">{p.period}
                                                            {(p.provisional_cost_source === 'stored_trade_and_confirmed_ledger' || partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count)) &&
                                                                <span className="block text-[10px] text-amber-400">{p.provisional_net_pnl !== undefined ? 'Provisional Net' : 'Confirmed costs'}{partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count) ? ` · ${partialCostScope(p.unconfirmed_cost_trade_count, p.trade_count)}` : ''}</span>}
                                                        </td>
                                                        <td className={`px-4 py-2 text-right font-mono ${pnlColor(pnl)}`}>{formatPnl(pnl)}</td>
                                                        <td className={`px-4 py-2 text-right font-mono ${pnlColor(returnPct)}`}>
                                                            {returnPct == null ? '-' : `${returnPct >= 0 ? '+' : ''}${returnPct.toFixed(2)}%`}
                                                        </td>
                                                    </>);
                                                })()}
                                                <td className="px-4 py-2 text-right font-mono text-gray-500">{safeFixed(p.provisional_total_fees ?? p.fees)}</td>
                                                <td className="px-4 py-2 text-right font-mono text-gray-500">{safeFixed(p.provisional_total_funding_fee ?? p.funding_fee)}</td>
                                                <td className="px-4 py-2 text-right text-gray-400">{p.trade_count}</td>
                                                <td className={`px-4 py-2 text-right ${(p.win_rate ?? 0) >= 50 ? 'text-green-400' : 'text-yellow-400'}`}>{safeFixed(p.win_rate, 1)}%</td>
                                            </tr>
                                        ))}
                                        {displayPeriodData.length === 0 && (
                                            <tr><td colSpan={7} className="px-4 py-8 text-center text-gray-600">No data for this period</td></tr>
                                        )}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    </>
                )}

                {!isLoading && data && data.trade_count === 0 && (
                    <div className="text-center text-gray-600 mt-8 bg-surface border border-border-subtle rounded-xl p-8 max-w-md mx-auto shadow-card">
                        {selectedPairs.length > 0 || selectedStrategies.length > 0
                            ? 'No closed trades match this filter.'
                            : 'No closed trades yet. Performance data will appear after your first completed trade.'}
                    </div>
                )}
            </div>
        </div>
    );
};

// --- Sub-components ---

const SummaryCard = ({ label, value, valueClass = 'text-gray-200', icon, sub }: {
    label: string;
    value: string;
    valueClass?: string;
    icon: ReactNode;
    sub?: string;
}) => (
    <div className="bg-surface border border-border-subtle rounded-xl p-4 shadow-card">
        <div className="flex items-center gap-1.5 text-gray-500 text-xs mb-2">
            {icon}
            {label}
        </div>
        <div className={`text-xl font-bold font-mono ${valueClass}`}>{value}</div>
        {sub && <div className="text-[11px] text-gray-600 mt-1">{sub}</div>}
    </div>
);

const MultiSelectFilter = ({ ariaLabel, allLabel, countLabel, options, selected, isOpen, onToggleOpen, onToggle }: {
    ariaLabel: string;
    allLabel: string;
    countLabel: string;
    options: string[];
    selected: string[];
    isOpen: boolean;
    onToggleOpen: () => void;
    onToggle: (value: string) => void;
}) => (
    <div className="relative">
        <button
            type="button"
            aria-label={ariaLabel}
            aria-expanded={isOpen}
            onClick={onToggleOpen}
            className={`inline-flex min-w-40 items-center justify-between gap-3 rounded-lg border px-3 py-2 text-sm transition-colors ${selected.length > 0
                ? 'border-blue-500/40 bg-blue-500/10 text-blue-300'
                : 'border-border-subtle bg-surface-elevated text-gray-300 hover:border-border-hover'
                }`}
        >
            <span className="truncate">
                {selected.length === 0 ? allLabel : selected.length === 1 ? selected[0] : `${selected.length} ${countLabel}`}
            </span>
            <ChevronDown className={`h-4 w-4 shrink-0 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
        </button>
        {isOpen && (
            <div className="absolute right-0 top-full z-30 mt-2 max-h-72 min-w-64 overflow-y-auto rounded-xl border border-border-subtle bg-surface-elevated p-2 shadow-2xl">
                <div className="px-2 pb-2 text-[10px] uppercase tracking-wider text-gray-500">Select multiple</div>
                {options.length === 0 ? (
                    <div className="px-2 py-3 text-xs text-gray-500">No options available</div>
                ) : options.map(option => (
                    <label key={option} className="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-2 text-sm text-gray-300 hover:bg-surface-overlay">
                        <input
                            type="checkbox"
                            checked={selected.includes(option)}
                            onChange={() => onToggle(option)}
                            className="h-4 w-4 rounded border-border-hover bg-surface accent-blue-500"
                        />
                        <span className="font-mono text-xs">{option}</span>
                    </label>
                ))}
            </div>
        )}
    </div>
);

const FilterChip = ({ label, onRemove }: { label: string; onRemove: () => void }) => (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-blue-500/25 bg-blue-500/10 py-1 pl-2.5 pr-1.5 text-xs text-blue-300">
        <span className="font-mono">{label}</span>
        <button type="button" aria-label={`Remove ${label}`} onClick={onRemove} className="rounded-full p-0.5 hover:bg-blue-400/20">
            <X className="h-3 w-3" />
        </button>
    </span>
);

const Th = ({ field, label, onSort, sortIcon, align = 'left' }: {
    field: SortField;
    label: string;
    onSort: (f: SortField) => void;
    sortIcon: ReactNode;
    align?: 'left' | 'right';
}) => (
    <th
        className={`px-4 py-2 font-medium cursor-pointer hover:text-gray-300 transition-colors select-none ${align === 'right' ? 'text-right' : 'text-left'}`}
        onClick={() => onSort(field)}
    >
        {label}{sortIcon}
    </th>
);
