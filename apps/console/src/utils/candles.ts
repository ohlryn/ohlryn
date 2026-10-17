import type { Candle } from '../types';

const sameIndicators = (a: Candle['indicators'], b: Candle['indicators']): boolean => {
    if (a === b) return true;
    const left = a ?? {};
    const right = b ?? {};
    const keys = Object.keys(left);
    return keys.length === Object.keys(right).length && keys.every(key => left[key] === right[key]);
};

export const sameCandle = (a: Candle, b: Candle): boolean =>
    a === b || (
        a.time === b.time && a.open === b.open && a.high === b.high && a.low === b.low
        && a.close === b.close && a.volume === b.volume && sameIndicators(a.indicators, b.indicators)
    );

/**
 * `existing` with the bars from `incoming` laid over its tail.
 *
 * An incremental read starts at the last bar already held, so its first bar
 * replaces that one and the rest are new. When nothing in it differs from what
 * is held, `existing` itself is returned: a chart that compares by identity then
 * has nothing to redraw, and a poll that found no new bar costs no render.
 */
export function mergeCandles(existing: Candle[], incoming: Candle[]): Candle[] {
    if (incoming.length === 0) return existing;
    if (existing.length === 0) return incoming;
    const from = incoming[0].time;
    let keep = existing.length;
    while (keep > 0 && existing[keep - 1].time >= from) keep--;
    const replaced = existing.slice(keep);
    if (replaced.length === incoming.length && replaced.every((candle, i) => sameCandle(candle, incoming[i]))) {
        return existing;
    }
    return [...existing.slice(0, keep), ...incoming];
}

/**
 * `existing` with `older` bars laid in front of its head.
 *
 * A scroll-back page is asked for strictly before the earliest bar already
 * held, so only bars that are still earlier than that are kept -- a server
 * too old to know `start`/`end` answers with its usual recent window, which
 * this drops in full rather than splice in as something older. Nothing to
 * add returns `existing` itself, the same "no bar, no render" contract
 * `mergeCandles` keeps for a poll that found nothing new.
 */
export function prependCandles(existing: Candle[], older: Candle[]): Candle[] {
    if (older.length === 0) return existing;
    if (existing.length === 0) return older;
    const before = existing[0].time;
    const leading = older.filter(candle => candle.time < before);
    if (leading.length === 0) return existing;
    return [...leading, ...existing];
}

/**
 * Decimal places a window's prices are written with, for a chart drawn before
 * the detail that states the instrument's precision has arrived. Read off the
 * newest bars, which sit on the venue's tick; a value only exponent notation
 * can write is taken as the widest precision a chart shows.
 */
export function pricePrecisionOf(candles: Candle[], fallback = 2): number {
    let places = -1;
    for (const candle of candles.slice(-50)) {
        for (const value of [candle.open, candle.high, candle.low, candle.close]) {
            if (!Number.isFinite(value)) continue;
            const text = String(value);
            const dot = text.indexOf('.');
            const written = text.includes('e') ? 8 : dot < 0 ? 0 : text.length - dot - 1;
            places = Math.max(places, Math.min(written, 8));
        }
    }
    return places < 0 ? fallback : places;
}
