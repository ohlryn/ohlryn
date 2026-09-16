export interface LiveKline {
    time: number;  // kline start time in seconds (UTC)
    open: number;
    high: number;
    low: number;
    close: number;
    volume: number;
}

export interface CandleSeed {
    time: number;
    open: number;
    high: number;
    low: number;
    close: number;
    volume?: number;
}

const TIMEFRAME_SECONDS: Record<string, number> = {
    '1m': 60,
    '3m': 180,
    '5m': 300,
    '15m': 900,
    '30m': 1800,
    '1h': 3600,
    '2h': 7200,
    '4h': 14400,
    '6h': 21600,
    '12h': 43200,
    '1d': 86400,
    '1w': 604800,
};

const MAX_LIVE_PRICE_DEVIATION = 0.5;
const MAX_LIVE_GAP_SECONDS = 3 * 24 * 60 * 60;

export function timeframeToSeconds(timeframe: string | undefined): number {
    if (!timeframe) return 60;
    return TIMEFRAME_SECONDS[timeframe] ?? 60;
}

function timestampToSeconds(timestamp: number | undefined): number {
    const raw = Number(timestamp);
    const value = Number.isFinite(raw) ? raw : Date.now();
    return value > 10_000_000_000 ? Math.floor(value / 1000) : Math.floor(value);
}

function hasValidOhlc(kline: LiveKline): boolean {
    return [kline.open, kline.high, kline.low, kline.close].every(v => Number.isFinite(v) && v > 0)
        && kline.high >= Math.max(kline.open, kline.close)
        && kline.low <= Math.min(kline.open, kline.close);
}

function isReasonablePriceMove(kline: LiveKline, referenceClose: number): boolean {
    if (!Number.isFinite(referenceClose) || referenceClose <= 0) return false;
    const maxPrice = Math.max(kline.open, kline.high, kline.low, kline.close);
    const minPrice = Math.min(kline.open, kline.high, kline.low, kline.close);
    return minPrice >= referenceClose * (1 - MAX_LIVE_PRICE_DEVIATION)
        && maxPrice <= referenceClose * (1 + MAX_LIVE_PRICE_DEVIATION);
}

export function mergePriceIntoLiveKline(
    previous: LiveKline | null,
    price: number,
    timestamp: number | undefined,
    timeframe: string | undefined,
    seed?: CandleSeed | null,
): LiveKline | null {
    if (!Number.isFinite(price) || price <= 0) return previous;

    const interval = timeframeToSeconds(timeframe);
    const seconds = timestampToSeconds(timestamp);
    const time = Math.floor(seconds / interval) * interval;

    if (previous && time < previous.time) return previous;

    if (previous && time === previous.time) {
        return {
            ...previous,
            high: Math.max(previous.high, price),
            low: Math.min(previous.low, price),
            close: price,
        };
    }

    if (seed && seed.time === time) {
        return {
            time,
            open: seed.open,
            high: Math.max(seed.high, price),
            low: Math.min(seed.low, price),
            close: price,
            volume: seed.volume ?? 0,
        };
    }

    return { time, open: price, high: price, low: price, close: price, volume: 0 };
}

export function shouldApplyLiveKline(
    liveKline: LiveKline,
    lastCandle: CandleSeed,
    previousCandle?: CandleSeed,
): boolean {
    if (!hasValidOhlc(liveKline)) return false;

    const gap = liveKline.time - lastCandle.time;
    if (gap < 0) return false;

    const interval = previousCandle ? lastCandle.time - previousCandle.time : 60;
    if (interval <= 0) return false;

    if (!isReasonablePriceMove(liveKline, lastCandle.close)) return false;

    // Same/next candle is the normal crypto path. Larger but recent gaps are valid for
    // sessioned markets (overnight/weekend) as long as the price is continuous.
    return gap <= interval || gap <= MAX_LIVE_GAP_SECONDS;
}
