import type { SeriesMarker, UTCTimestamp } from 'lightweight-charts';
import type { Candle, ManualFill } from '../types';

export const candleEnd = (time: number, seconds: number, timeframe?: string) => timeframe === '1M'
    ? Date.UTC(new Date(time * 1000).getUTCFullYear(), new Date(time * 1000).getUTCMonth() + 1, 1) / 1000
    : time + seconds;
export const fillEffect = (fill: ManualFill) => fill.effect === 'open' ? 'ENTRY' : fill.effect.toUpperCase();
export type FillGroup = { id: string; time: number; fills: ManualFill[]; marker: SeriesMarker<UTCTimestamp> };

/** A flag represents its containing candle, never a nearest available candle. */
export function mapManualFills(fills: ManualFill[], candles: Candle[], seconds: number, timeframe: string | undefined, instrument: string): FillGroup[] {
    const groups = new Map<number, ManualFill[]>();
    const unique = new Map(fills.map(fill => [fill.id, fill]));
    for (const fill of [...unique.values()].sort((a,b) => Date.parse(a.at)-Date.parse(b.at) || a.id.localeCompare(b.id,undefined,{numeric:true}))) {
        if (fill.instrument_id !== instrument || !Number.isFinite(fill.price) || fill.price <= 0 || !Number.isFinite(fill.quantity) || fill.quantity <= 0) continue;
        const at = Date.parse(fill.at)/1000;
        const candle = candles.find(row => at >= row.time && at < candleEnd(row.time,seconds,timeframe));
        if (!candle) continue;
        groups.set(candle.time,[...(groups.get(candle.time) ?? []),fill]);
    }
    return [...groups].map(([time, rows]) => {
        const buy = (fill: ManualFill) => (fill.effect === 'open' || fill.effect === 'add') === (fill.side === 'long');
        const allBuy = rows.every(buy), allSell = rows.every(row => !buy(row));
        const id = `fill:${time}`;
        const marker: SeriesMarker<UTCTimestamp> = {
            id, time: time as UTCTimestamp,
            ...(rows.length===1
                ? {position:allSell?'atPriceTop' as const:'atPriceBottom' as const,price:rows[0].price}
                : {position:allSell?'aboveBar' as const:'belowBar' as const}),
            shape: allBuy ? 'arrowUp' : allSell ? 'arrowDown' : 'circle',
            color: allBuy ? '#22c55e' : allSell ? '#ef4444' : '#f59e0b',
            text: rows.length === 1 ? `${fillEffect(rows[0])} ${rows[0].side === 'long' ? 'L' : 'S'}` : `${rows.length} fills`,
        };
        return {id,time,fills:rows,marker};
    });
}
