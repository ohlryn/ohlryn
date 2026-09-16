import { describe, expect, it, vi } from 'vitest';
import { mergePriceIntoLiveKline, shouldApplyLiveKline } from './liveKline';

describe('mergePriceIntoLiveKline', () => {
    it('가격-only 스트림도 현재 timeframe 봉을 생성한다', () => {
        const kline = mergePriceIntoLiveKline(null, 101, 1_700_000_050_000, '1m');

        expect(kline).toEqual({
            time: 1_700_000_040,
            open: 101,
            high: 101,
            low: 101,
            close: 101,
            volume: 0,
        });
    });

    it('같은 봉이면 close/high/low만 갱신한다', () => {
        const prev = { time: 1_700_000_040, open: 100, high: 102, low: 99, close: 101, volume: 0 };

        const kline = mergePriceIntoLiveKline(prev, 98, 1_700_000_050_000, '1m');

        expect(kline).toEqual({ ...prev, low: 98, close: 98 });
    });

    it('이전 봉으로 역행하는 가격 업데이트는 무시한다', () => {
        const prev = { time: 1_700_000_100, open: 100, high: 102, low: 99, close: 101, volume: 0 };

        const kline = mergePriceIntoLiveKline(prev, 98, 1_700_000_050_000, '1m');

        expect(kline).toBe(prev);
    });

    it('timestamp가 없거나 잘못되면 현재 시간을 기준으로 봉을 만든다', () => {
        vi.useFakeTimers();
        try {
            vi.setSystemTime(1_700_000_050_000);

            const kline = mergePriceIntoLiveKline(null, 101, Number.NaN, '1m');

            expect(kline?.time).toBe(1_700_000_040);
        } finally {
            vi.useRealTimers();
        }
    });
});

describe('shouldApplyLiveKline', () => {
    const previous = { time: 1_700_000_000, open: 100, high: 101, low: 99, close: 100, volume: 1 };
    const last = { time: 1_700_000_060, open: 100, high: 102, low: 99, close: 100, volume: 1 };

    it('같은 봉 또는 다음 봉의 정상 가격은 허용한다', () => {
        expect(shouldApplyLiveKline(
            { time: 1_700_000_120, open: 101, high: 102, low: 100, close: 101, volume: 0 },
            last,
            previous,
        )).toBe(true);
    });

    it('세션 갭처럼 시간이 많이 건너뛰어도 가격이 연속적이면 허용한다', () => {
        expect(shouldApplyLiveKline(
            { time: 1_700_036_060, open: 101, high: 102, low: 100, close: 101, volume: 0 },
            last,
            previous,
        )).toBe(true);
    });

    it('시간이 역행하는 live kline은 무시한다', () => {
        expect(shouldApplyLiveKline(
            { time: 1_700_000_000, open: 101, high: 102, low: 100, close: 101, volume: 0 },
            last,
            previous,
        )).toBe(false);
    });

    it('마지막 REST close와 너무 차이나는 live kline은 무시한다', () => {
        expect(shouldApplyLiveKline(
            { time: 1_700_000_120, open: 10_000, high: 10_100, low: 9_900, close: 10_050, volume: 0 },
            last,
            previous,
        )).toBe(false);
    });
});
