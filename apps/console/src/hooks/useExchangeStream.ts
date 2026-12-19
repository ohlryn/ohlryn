import { useEffect, useMemo, useRef, useState } from 'react';
import type { Candle } from '../types';
import { usePageActive } from './usePageActive';
import { mergePriceIntoLiveKline, type CandleSeed, type LiveKline } from '../utils/liveKline';

export type { LiveKline } from '../utils/liveKline';

/** Convert pair like "BTC/USDT:USDT" → "BTCUSDT" */
function cleanSymbol(pair: string, exchange: string): string {
    if (exchange === 'bybit' && pair.endsWith('/USDC:USDC')) {
        return pair.split('/')[0] + 'PERP';
    }
    return pair.split(':')[0].replace('/', '');
}

/** Convert timeframe for Bybit kline topic (e.g. "1h"→"60", "4h"→"240", "1d"→"D") */
function bybitInterval(tf: string): string {
    const map: Record<string, string> = {
        '1m': '1', '3m': '3', '5m': '5', '15m': '15', '30m': '30',
        '1h': '60', '2h': '120', '4h': '240', '6h': '360', '12h': '720',
        '1d': 'D', '1w': 'W', '1M': 'M',
    };
    return map[tf] ?? tf;
}

interface ExchangeStreamResult {
    price: number | null;
    kline: LiveKline | null;
}

/** A hidden tab keeps its price connection this long before closing it. */
export const HIDDEN_TAB_CLOSE_MS = 30_000;

export function useExchangeStream(
    exchange: string | undefined,
    pair: string | undefined,
    timeframe: string | undefined,
    backendUrl?: string,
    username?: string,
    password?: string,
    latestCandle?: Candle | null,
    fallbackPrice?: number | null,
    wanted: boolean = true,
): ExchangeStreamResult {
    const pageActive = usePageActive(HIDDEN_TAB_CLOSE_MS);
    const enabled = wanted && pageActive;
    const sourceKey = useMemo(
        () => enabled && pair && timeframe
            ? Symbol(`exchange-stream-source:${exchange ?? 'fallback'}:${Boolean(backendUrl)}:${Boolean(username)}:${Boolean(password)}`)
            : null,
        [enabled, exchange, pair, timeframe, backendUrl, username, password],
    );
    const [streamState, setStreamState] = useState<ExchangeStreamResult & { sourceKey: symbol | null }>({
        sourceKey,
        price: null,
        kline: null,
    });
    const wsRef = useRef<WebSocket | null>(null);
    const klineRef = useRef<LiveKline | null>(null);
    const latestCandleRef = useRef<CandleSeed | null>(null);
    const reconnectTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
    const reconnectDelay = useRef(3000);
    const pingTimer = useRef<ReturnType<typeof setInterval>>(undefined);

    useEffect(() => {
        latestCandleRef.current = latestCandle ? {
            time: latestCandle.time,
            open: latestCandle.open,
            high: latestCandle.high,
            low: latestCandle.low,
            close: latestCandle.close,
            volume: latestCandle.volume,
        } : null;
    }, [latestCandle]);

    useEffect(() => {
        if (!enabled || !exchange || !pair || !timeframe) {
            klineRef.current = null;
            return;
        }

        const publish = (update: Partial<ExchangeStreamResult>) => {
            setStreamState(current => ({
                sourceKey,
                price: current.sourceKey === sourceKey ? current.price : null,
                kline: current.sourceKey === sourceKey ? current.kline : null,
                ...update,
            }));
        };
        const publishPrice = (nextPrice: number) => publish({ price: nextPrice });
        const publishKline = (nextKline: LiveKline) => publish({ kline: nextKline });

        const ex = exchange.toLowerCase();
        const symbol = cleanSymbol(pair, ex);
        const tf = timeframe;
        let disposed = false;

        function cleanup() {
            disposed = true;
            clearTimeout(reconnectTimer.current);
            clearInterval(pingTimer.current);
            if (wsRef.current) {
                wsRef.current.onopen = null;
                wsRef.current.onmessage = null;
                wsRef.current.onclose = null;
                wsRef.current.onerror = null;
                wsRef.current.close();
                wsRef.current = null;
            }
        }

        function connect() {
            if (disposed) return;

            let url: string;
            let subscribeMsg: string;

            if (ex === 'binance') {
                url = 'wss://fstream.binance.com/market/stream';
                const sym = symbol.toLowerCase();
                subscribeMsg = JSON.stringify({
                    method: 'SUBSCRIBE',
                    params: [`${sym}@kline_${tf}`],
                    id: 1,
                });
            } else if (ex === 'bybit') {
                url = 'wss://stream.bybit.com/v5/public/linear';
                const sym = symbol.toUpperCase();
                const interval = bybitInterval(tf);
                subscribeMsg = JSON.stringify({
                    op: 'subscribe',
                    args: [`kline.${interval}.${sym}`, `tickers.${sym}`],
                });
            } else if (ex === 'kis' && backendUrl) {
                const wsProtocol = backendUrl.startsWith('https') ? 'wss' : 'ws';
                const host = backendUrl.replace(/^https?:\/\//, '');
                const token = btoa(`${username ?? ''}:${password ?? ''}`);
                url = `${wsProtocol}://${host}/api/v1/ws/price?token=${token}`;
                subscribeMsg = JSON.stringify({ pairs: [pair] });
            } else {
                return;
            }

            const ws = new WebSocket(url);
            wsRef.current = ws;

            ws.onopen = () => {
                if (disposed || wsRef.current !== ws) return;
                reconnectDelay.current = 3000;
                ws.send(subscribeMsg);

                if (ex === 'bybit') {
                    pingTimer.current = setInterval(() => {
                        if (ws.readyState === WebSocket.OPEN) {
                            ws.send('{"op":"ping"}');
                        }
                    }, 20000);
                }
            };

            ws.onmessage = (event) => {
                if (disposed || wsRef.current !== ws) return;

                try {
                    const msg = JSON.parse(event.data);

                    if (ex === 'kis') {
                        // Backend relay: {"pair": "AAPL", "price": 195.5, "timestamp": ...}
                        if (msg.price != null) {
                            if (msg.pair && msg.pair !== pair) return;
                            const p = Number(msg.price);
                            if (!Number.isFinite(p) || p <= 0) return;

                            publishPrice(p);

                            const updated = mergePriceIntoLiveKline(
                                klineRef.current,
                                p,
                                Number(msg.timestamp),
                                tf,
                                latestCandleRef.current,
                            );
                            if (updated && updated !== klineRef.current) {
                                klineRef.current = updated;
                                publishKline(updated);
                            }
                        }
                    } else if (ex === 'binance') {
                        const k = msg?.data?.k;
                        if (k) {
                            if (k.s && k.s !== symbol.toUpperCase()) return;
                            const nextKline = {
                                time: Math.floor(k.t / 1000),
                                open: parseFloat(k.o),
                                high: parseFloat(k.h),
                                low: parseFloat(k.l),
                                close: parseFloat(k.c),
                                volume: parseFloat(k.v),
                            };
                            if ([nextKline.open, nextKline.high, nextKline.low, nextKline.close].some(v => !Number.isFinite(v))) return;
                            klineRef.current = nextKline;
                            publishKline(nextKline);
                            publishPrice(nextKline.close);
                        }
                    } else {
                        // bybit
                        const topic = msg?.topic as string | undefined;
                        if (topic?.startsWith('kline.')) {
                            const d = msg.data?.[0];
                            if (d) {
                                if (d.symbol && d.symbol !== symbol.toUpperCase()) return;
                                const k: LiveKline = {
                                    time: Math.floor(d.start / 1000),
                                    open: parseFloat(d.open),
                                    high: parseFloat(d.high),
                                    low: parseFloat(d.low),
                                    close: parseFloat(d.close),
                                    volume: parseFloat(d.volume),
                                };
                                if ([k.open, k.high, k.low, k.close].some(v => !Number.isFinite(v))) return;
                                klineRef.current = k;
                                publishKline(k);
                                publishPrice(k.close);
                            }
                        } else if (topic?.startsWith('tickers.')) {
                            const lp = msg.data?.lastPrice;
                            if (lp) {
                                if (msg.data?.symbol && msg.data.symbol !== symbol.toUpperCase()) return;
                                const p = parseFloat(lp);
                                if (!Number.isFinite(p) || p <= 0) return;
                                publishPrice(p);
                                const updated = mergePriceIntoLiveKline(
                                    klineRef.current,
                                    p,
                                    Number(msg.ts),
                                    tf,
                                    latestCandleRef.current,
                                );
                                if (updated && updated !== klineRef.current) {
                                    klineRef.current = updated;
                                    publishKline(updated);
                                }
                            }
                        }
                    }
                } catch { /* ignore parse errors */ }
            };

            ws.onclose = () => {
                clearInterval(pingTimer.current);
                if (!disposed && wsRef.current === ws) {
                    reconnectTimer.current = setTimeout(() => {
                        reconnectDelay.current = Math.min(reconnectDelay.current * 2, 30000);
                        connect();
                    }, reconnectDelay.current);
                }
            };

            ws.onerror = () => {
                if (disposed || wsRef.current !== ws) return;
                ws.close();
            };
        }

        klineRef.current = null;
        connect();

        return cleanup;
    }, [enabled, exchange, pair, timeframe, backendUrl, username, password, sourceKey]);

    useEffect(() => {
        if (!enabled) return;
        if (!timeframe || fallbackPrice == null) return;

        const updated = mergePriceIntoLiveKline(
            klineRef.current,
            fallbackPrice,
            undefined,
            timeframe,
            latestCandleRef.current,
        );
        if (updated && updated !== klineRef.current) {
            klineRef.current = updated;
            setStreamState(current => ({
                sourceKey,
                price: current.sourceKey === sourceKey ? current.price : null,
                kline: updated,
            }));
        }
    }, [enabled, fallbackPrice, timeframe, latestCandle, pair, sourceKey]);

    return streamState.sourceKey === sourceKey
        ? { price: streamState.price, kline: streamState.kline }
        : { price: null, kline: null };
}
