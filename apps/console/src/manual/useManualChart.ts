import { useCallback, useEffect, useRef, useState } from 'react';
import type { BotConnection } from '../store/connectionStore';
import type {
    Candle,
    ChartCalculation,
    ChartCapabilities,
    ChartPage,
    ChartSetting,
} from '../types';
import {
    getManualCandles,
    getManualChartCapabilities,
    getManualChartIndicators,
    getManualChartPage,
} from '../services/api';
import { getErrorMessage, isAbortError } from '../utils/errors';

function chartError(error: unknown, fallback: string): string {
    const detail = (
        error as {
            response?: {
                data?: { detail?: { code?: string; reason?: string } };
            };
        }
    )?.response?.data?.detail;
    return (
        detail?.code?.replaceAll('_', ' ') ??
        detail?.reason ??
        getErrorMessage(error, fallback)
    );
}

export function mergeChartCandles(previous: Candle[], page: Candle[]) {
    return Array.from(
        new Map([...previous, ...page].map((row) => [row.time, row])).values(),
    ).sort((a, b) => a.time - b.time);
}
type ChartState = {
    key: string;
    mode: 'loading' | 'ready' | 'legacy' | 'error';
    capabilities: ChartCapabilities | null;
    candles: Candle[];
    page: ChartPage | null;
    loadingMore: boolean;
    historyPaused: boolean;
    error: string | null;
};
const empty: ChartState = {
    key: '',
    mode: 'loading',
    capabilities: null,
    candles: [],
    page: null,
    loadingMore: false,
    historyPaused: false,
    error: null,
};

/** Owns the merged history; polling can only replace matching timestamps. */
export function useManualChartData(
    connection: BotConnection | undefined,
    instrument: string,
    timeframe: string,
) {
    const key = `${connection?.id}:${connection?.url}:${instrument}:${timeframe}`;
    const [state, setState] = useState<ChartState>(empty);
    const [retry, setRetry] = useState(0);
    const active = useRef<{
        key: string;
        loadMore: () => Promise<void>;
    } | null>(null);
    useEffect(() => {
        if (!connection || !instrument) return;
        const controller = new AbortController();
        const { signal } = controller;
        let current = { ...empty, key };
        let latestBusy = false;
        const update = (delta: Partial<ChartState>) => {
            if (signal.aborted) return;
            current = { ...current, ...delta };
            setState(current);
        };
        const latest = async () => {
            if (latestBusy || signal.aborted) return;
            latestBusy = true;
            try {
                if (current.mode === 'legacy') {
                    const rows = await getManualCandles(
                        connection,
                        instrument,
                        timeframe,
                        300,
                        signal,
                    );
                    update({
                        candles: mergeChartCandles(current.candles, rows),
                        error: null,
                    });
                } else if (current.mode === 'ready') {
                    const page = await getManualChartPage(
                        connection,
                        instrument,
                        timeframe,
                        undefined,
                        signal,
                    );
                    update({
                        candles: mergeChartCandles(
                            current.candles,
                            page.candles,
                        ),
                        ...(current.page ? {} : { page }),
                        error: null,
                    });
                }
            } catch (error) {
                if (!isAbortError(error))
                    update({
                        error: getErrorMessage(
                            error,
                            'Chart data could not be refreshed. Retry shortly.',
                        ),
                    });
            } finally {
                latestBusy = false;
            }
        };
        const loadMore = async () => {
            if (
                signal.aborted ||
                current.loadingMore ||
                current.mode !== 'ready' ||
                current.page?.has_more === false
            )
                return;
            let cursor = current.page?.next_before;
            if (cursor == null) {
                update({ historyPaused: true });
                return;
            }
            update({ loadingMore: true, error: null, historyPaused: false });
            try {
                for (let attempt = 0; attempt < 3; attempt++) {
                    const page = await getManualChartPage(
                        connection,
                        instrument,
                        timeframe,
                        cursor,
                        signal,
                    );
                    if (signal.aborted) return;
                    const added = page.candles.some(
                        (row) =>
                            !current.candles.some(
                                (old) => old.time === row.time,
                            ),
                    );
                    update({
                        candles: mergeChartCandles(
                            current.candles,
                            page.candles,
                        ),
                        page,
                    });
                    if (added || page.has_more === false) return;
                    const next = page.next_before;
                    if (next == null || next >= cursor) break;
                    cursor = next;
                }
                update({ historyPaused: true });
            } catch (error) {
                if (!isAbortError(error))
                    update({
                        historyPaused: true,
                        error: getErrorMessage(
                            error,
                            'Older candles failed to load. Retry.',
                        ),
                    });
            } finally {
                update({ loadingMore: false });
            }
        };
        active.current = { key, loadMore };
        const initialize = async () => {
            update({ ...empty, key });
            try {
                const capabilities = await getManualChartCapabilities(
                    connection,
                    instrument,
                    signal,
                );
                if (capabilities.version !== 1) {
                    update({ mode: 'legacy' });
                } else {
                    update({ capabilities, mode: 'ready' });
                }
            } catch (error) {
                if (signal.aborted) return;
                const status = (error as { response?: { status?: number } })
                    .response?.status;
                if (status === 404) update({ mode: 'legacy' });
                else {
                    update({
                        mode: 'error',
                        error: getErrorMessage(
                            error,
                            'Chart capabilities could not be loaded.',
                        ),
                    });
                    return;
                }
            }
            if (!signal.aborted) await latest();
        };
        void initialize();
        const timer = setInterval(() => {
            void latest();
        }, 15_000);
        return () => {
            controller.abort();
            clearInterval(timer);
        };
    }, [connection, instrument, timeframe, key, retry]);
    const loadMore = useCallback(async () => {
        if (active.current?.key === key) await active.current.loadMore();
    }, [key]);
    return {
        ...(state.key === key ? state : empty),
        loadMore,
        retry: useCallback(() => setRetry((value) => value + 1), []),
    };
}

export function useChartSettings(connectionId: string, instrument: string) {
    const key = `manual-chart:${connectionId}:${instrument}`;
    const [state, setState] = useState<{
        key: string;
        settings: ChartSetting[];
    }>({ key: '', settings: [] });
    let settings = state.settings;
    if (state.key !== key) {
        try {
            const stored: unknown = JSON.parse(
                localStorage.getItem(key) ?? '[]',
            );
            settings = Array.isArray(stored)
                ? stored
                      .filter(
                          (item): item is ChartSetting =>
                              typeof item?.instance_id === 'string' &&
                              typeof item?.id === 'string' &&
                              item?.params &&
                              typeof item.params === 'object' &&
                              Array.isArray(item.hiddenColumns) &&
                              typeof item.visible === 'boolean',
                      )
                      .slice(0, 10)
                : [];
        } catch {
            settings = [];
        }
        setState({ key, settings });
    }
    const save = (next: ChartSetting[]) => {
        setState({ key, settings: next });
        try {
            localStorage.setItem(key, JSON.stringify(next));
        } catch {
            /* Session settings still work without storage. */
        }
    };
    return { settings, save };
}

/** Each response replaces one whole revision. Old origins are never stitched. */
export function useChartCalculation(
    connection: BotConnection | undefined,
    instrument: string,
    timeframe: string,
    candles: Candle[],
    settings: ChartSetting[],
    enabled: boolean,
    visibleWindow?: { start: number; end: number },
) {
    const [state, setState] = useState<{
        key: string;
        context: string;
        calculation: ChartCalculation | null;
        loading: boolean;
        error: string | null;
    }>({
        key: '',
        context: '',
        calculation: null,
        loading: false,
        error: null,
    });
    const start =
        visibleWindow?.start ?? candles.at(-5000)?.time ?? candles[0]?.time;
    const end = visibleWindow?.end ?? candles.at(-1)?.time;
    const specs = JSON.stringify(
        settings.map(({ id, instance_id, params, pane }) => ({
            id,
            instance_id,
            params,
            pane,
        })),
    );
    const context = `${connection?.id}:${connection?.url}:${instrument}:${timeframe}:${specs}`;
    const key = `${context}:${start}:${end}`;
    useEffect(() => {
        if (
            !enabled ||
            !connection ||
            start == null ||
            end == null ||
            !JSON.parse(specs).length
        )
            return;
        const controller = new AbortController();
        const timer = setTimeout(() => {
            setState((previous) => ({
                key,
                context,
                calculation:
                    previous.context === context ? previous.calculation : null,
                loading: true,
                error: null,
            }));
            void getManualChartIndicators(
                connection,
                instrument,
                timeframe,
                start,
                end,
                JSON.parse(specs),
                controller.signal,
            ).then(
                (calculation) => {
                    if (!controller.signal.aborted)
                        setState({
                            key,
                            context,
                            calculation,
                            loading: false,
                            error: null,
                        });
                },
                (error) => {
                    if (!controller.signal.aborted)
                        setState({
                            key,
                            context,
                            calculation: null,
                            loading: false,
                            error: chartError(
                                error,
                                'Indicator calculation failed.',
                            ),
                        });
                },
            );
        }, 250);
        return () => {
            clearTimeout(timer);
            controller.abort();
        };
    }, [
        connection,
        instrument,
        timeframe,
        start,
        end,
        specs,
        key,
        context,
        enabled,
        candles,
    ]);
    const current =
        state.key === key && enabled && settings.length
            ? state
            : {
                  calculation:
                      enabled && settings.length && state.context === context
                          ? state.calculation
                          : null,
                  loading:
                      enabled && !!settings.length && state.context === context,
                  error: null,
              };
    return current;
}
