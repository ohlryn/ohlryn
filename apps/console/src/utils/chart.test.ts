import { describe, it, expect } from 'vitest';
import { dedupeByTime } from './chart';

describe('dedupeByTime', () => {
    it('정렬되지 않은 데이터를 time 오름차순으로 정렬한다', () => {
        // lightweight-charts는 strictly ascending을 요구하므로 정렬은 필수
        const out = dedupeByTime([
            { time: 3, v: 'c' },
            { time: 1, v: 'a' },
            { time: 2, v: 'b' },
        ]);
        expect(out.map(p => p.time)).toEqual([1, 2, 3]);
    });

    it('중복 time을 제거하고 마지막 값을 남긴다 (백엔드 keep=last와 일치)', () => {
        // 중복 timestamp 1개만 있어도 setData가 assertion 크래시하므로 방어
        const out = dedupeByTime([
            { time: 1, v: 'a' },
            { time: 1, v: 'a2' },
            { time: 2, v: 'b' },
        ]);
        expect(out).toEqual([
            { time: 1, v: 'a2' },
            { time: 2, v: 'b' },
        ]);
    });

    it('중복이 없으면 순서만 보장한 동일 내용을 반환한다', () => {
        const out = dedupeByTime([{ time: 5, v: 'x' }, { time: 6, v: 'y' }]);
        expect(out.map(p => p.time)).toEqual([5, 6]);
    });

    it('빈 배열을 안전하게 처리한다', () => {
        expect(dedupeByTime([])).toEqual([]);
    });
});
