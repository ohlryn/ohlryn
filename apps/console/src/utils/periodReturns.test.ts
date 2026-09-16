import { describe, it, expect } from 'vitest';
import { periodReturnPcts } from './periodReturns';

describe('periodReturnPcts', () => {
    it('각 기간을 "월초 자본"(초기자본 + 직전까지 누적 PnL) 대비로 정규화한다', () => {
        // 고정 초기자본 대비가 아니라, 자본 성장을 반영한 기간별 시작자본 대비
        const out = periodReturnPcts(
            [
                { period: '2025-01', pnl: 100 },
                { period: '2025-02', pnl: 110 },
            ],
            1000,
        );
        expect(out.get('2025-01')).toBeCloseTo(10, 6); // 100 / 1000
        expect(out.get('2025-02')).toBeCloseTo(10, 6); // 110 / 1100 (성장 반영)
    });

    it('고정 초기자본 대비로는 100%를 초과하던 큰 수익 달을, 시작자본 대비로 완화한다', () => {
        // 초기 1000, 1달차 +1500 → 2달차 시작자본 2500. +2000이면 80% (고정대비 200% 왜곡 아님)
        const out = periodReturnPcts(
            [
                { period: '2025-01', pnl: 1500 },
                { period: '2025-02', pnl: 2000 },
            ],
            1000,
        );
        expect(out.get('2025-01')).toBeCloseTo(150, 6);
        expect(out.get('2025-02')).toBeCloseTo(80, 6); // 2000 / 2500
    });

    it('시작자본이 0 이하이면 null을 반환한다 (분모 방어)', () => {
        const out = periodReturnPcts([{ period: '2025-01', pnl: 50 }], 0);
        expect(out.get('2025-01')).toBeNull();
    });

    it('입력 순서와 무관하게 period 정렬 기준 시간순으로 누적한다', () => {
        // 표시용으로 역순 입력이 들어와도 누적은 시간순이어야 한다
        const out = periodReturnPcts(
            [
                { period: '2025-02', pnl: 110 },
                { period: '2025-01', pnl: 100 },
            ],
            1000,
        );
        expect(out.get('2025-01')).toBeCloseTo(10, 6);
        expect(out.get('2025-02')).toBeCloseTo(10, 6);
    });

    it('빈 입력을 안전하게 처리한다', () => {
        expect(periodReturnPcts([], 1000).size).toBe(0);
    });
});
