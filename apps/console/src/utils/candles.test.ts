import { describe, expect, it } from 'vitest';
import type { Candle } from '../types';
import { mergeCandles, prependCandles, pricePrecisionOf } from './candles';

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

describe('prependCandles', () => {
    it('받은 과거 봉이 없으면 가진 배열 그대로다', () => {
        const held = [bar(10, 1)];
        expect(prependCandles(held, [])).toBe(held);
    });

    it('가진 것이 없으면 받은 것이 전부다', () => {
        const older = [bar(1, 1), bar(2, 2)];
        expect(prependCandles([], older)).toBe(older);
    });

    it('받은 과거 봉을 앞에 붙이고 기존 객체는 그대로 유지한다', () => {
        const held = [bar(10, 10), bar(11, 11)];
        const older = [bar(8, 8), bar(9, 9)];
        const merged = prependCandles(held, older);

        expect(merged.map(c => c.time)).toEqual([8, 9, 10, 11]);
        expect(merged[2]).toBe(held[0]);
        expect(merged[3]).toBe(held[1]);
    });

    it('이미 가진 머리 시각 이상인 받은 봉은 버린다 -- 겹치는 부분은 기존 것이 이긴다', () => {
        const held = [bar(10, 10), bar(11, 11)];
        const older = [bar(9, 9), bar(10, 999), bar(11, 999)];
        const merged = prependCandles(held, older);

        expect(merged.map(c => [c.time, c.close])).toEqual([[9, 9], [10, 10], [11, 11]]);
        expect(merged[1]).toBe(held[0]);
        expect(merged[2]).toBe(held[1]);
    });

    it('구버전 서버가 기간을 무시하고 최근 봉을 돌려주면(모두 머리 시각 이상) 가진 배열 그대로다', () => {
        const held = [bar(10, 10), bar(11, 11)];
        const legacyResponse = [bar(10, 10), bar(11, 11)];
        expect(prependCandles(held, legacyResponse)).toBe(held);
    });
});

describe('pricePrecisionOf', () => {
    const priced = (...closes: number[]): Candle[] => closes.map((close, i) => ({ time: i, open: close, high: close, low: close, close, volume: 1 }));

    it('reads the widest decimals the newest bars are written with', () => {
        expect(pricePrecisionOf(priced(60000.1, 60010, 60005.5))).toBe(1);
        expect(pricePrecisionOf(priced(0.20123, 0.2015, 0.201))).toBe(5);
        expect(pricePrecisionOf(priced(105, 110))).toBe(0);
    });

    it('caps what only exponent notation writes and falls back when there is nothing to read', () => {
        expect(pricePrecisionOf(priced(1e-7))).toBe(8);
        expect(pricePrecisionOf([])).toBe(2);
    });
});
