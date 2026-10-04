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
