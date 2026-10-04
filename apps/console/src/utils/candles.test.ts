import { describe, expect, it } from 'vitest';
import type { Candle } from '../types';
import { mergeCandles } from './candles';

const bar = (time: number, close: number, indicators?: Candle['indicators']): Candle =>
    ({ time, open: close, high: close, low: close, close, volume: 1, indicators }) as Candle;

describe('mergeCandles', () => {
    it('받은 것이 없으면 가진 배열 그대로다', () => {
        const held = [bar(1, 1)];
        expect(mergeCandles(held, [])).toBe(held);
    });

    it('가진 것이 없으면 받은 것이 전부다', () => {
        const incoming = [bar(1, 1), bar(2, 2)];
        expect(mergeCandles([], incoming)).toBe(incoming);
    });

    it('마지막 봉을 다시 받았고 달라진 것이 없으면 같은 배열을 돌려준다', () => {
        const held = [bar(1, 1), bar(2, 2)];
        expect(mergeCandles(held, [bar(2, 2)])).toBe(held);
    });

    it('지표 값이 같아도 다르면 바뀐 것으로 본다', () => {
        const held = [bar(1, 1), bar(2, 2, { sma: 1 })];
        expect(mergeCandles(held, [bar(2, 2, { sma: 1 })])).toBe(held);
        expect(mergeCandles(held, [bar(2, 2, { sma: 2 })])).not.toBe(held);
    });

    it('마지막 봉이 바뀌고 새 봉이 있으면 그 자리부터 덮고, 앞쪽은 같은 객체를 유지한다', () => {
        const held = [bar(1, 1), bar(2, 2), bar(3, 3)];
        const merged = mergeCandles(held, [bar(3, 33), bar(4, 4)]);

        expect(merged.map(c => [c.time, c.close])).toEqual([[1, 1], [2, 2], [3, 33], [4, 4]]);
        expect(merged[0]).toBe(held[0]);
        expect(merged[1]).toBe(held[1]);
    });

    it('새 봉만 붙고 마지막 봉이 같으면 새 배열이지만 앞쪽 객체는 유지한다', () => {
        const held = [bar(1, 1), bar(2, 2)];
        const merged = mergeCandles(held, [bar(2, 2), bar(3, 3)]);

        expect(merged).not.toBe(held);
        expect(merged.map(c => c.time)).toEqual([1, 2, 3]);
        expect(merged[0]).toBe(held[0]);
    });
});
