import { describe, expect, it } from 'vitest';

import { costColorClass, deriveCostSummary } from './cost';

describe('deriveCostSummary', () => {
    it('백엔드가 제공한 total_costs/net_pnl 값을 우선 사용한다', () => {
        // 백엔드가 cost ledger 기반으로 채운 값을 그대로 신뢰한다
        const result = deriveCostSummary({
            pnl: 100,
            fees: 0.5,
            funding: -0.2,
            totalCosts: 0.3,
            netPnl: 99.7,
        });
        expect(result.totalCosts).toBeCloseTo(0.3);
        expect(result.netPnl).toBeCloseTo(99.7);
        expect(result.funding).toBeCloseTo(-0.2);
    });

    it('비용 필드가 없는 구버전 응답은 fees+funding, pnl-totalCosts로 폴백 계산한다', () => {
        // total_costs/net_pnl을 보내지 않던 과거 응답 호환
        const result = deriveCostSummary({
            pnl: 100,
            fees: 0.5,
            funding: -0.2,
            totalCosts: undefined,
            netPnl: undefined,
        });
        expect(result.totalCosts).toBeCloseTo(0.3);
        expect(result.netPnl).toBeCloseTo(99.7);
    });

    it('open trade의 null pnl은 0으로 다루되 비용은 그대로 센다', () => {
        // open trade는 pnl이 null일 수 있다. 미상인 비용과 달리 이건 "아직 실현이 없다"라서
        // 0으로 다루는 것이 맞다 — funding=null(미상)의 처리와 구분된다.
        const result = deriveCostSummary({ pnl: null, fees: 0.5, funding: 0 });
        expect(result.funding).toBe(0);
        expect(result.totalCosts).toBeCloseTo(0.5);
        expect(result.netPnl).toBeCloseTo(-0.5);
    });
});

describe('costColorClass', () => {
    it('수취(<=0)는 초록, 지불(>0)은 노랑으로 칠한다', () => {
        // 부호 규칙을 화면 전반에서 일관되게 표현한다
        expect(costColorClass(-0.2)).toBe('text-green-400');
        expect(costColorClass(0)).toBe('text-green-400');
        expect(costColorClass(0.5)).toBe('text-yellow-400');
    });
});

it('preserves explicitly unavailable commission instead of inventing net PnL', () => {
    expect(deriveCostSummary({ pnl: 100, fees: null, funding: -0.2, totalCosts: null, netPnl: null }))
        .toEqual({ funding: -0.2, totalCosts: null, netPnl: null });
});

it('keeps an unestablished cost unknown instead of deriving a confident number', () => {
    // 백엔드는 funding/total/net 세 값을 모두 null로 보내 "아직 확립되지 않았다"고 말한다.
    // null을 0으로 접으면 그 미상이 "펀딩을 내지 않았다"는 적극적 주장으로 바뀐다.
    expect(deriveCostSummary({ pnl: 100, fees: 7, funding: null, totalCosts: null, netPnl: null }))
        .toEqual({ funding: null, totalCosts: null, netPnl: null });
});

it('still derives for a legacy response that never carried the cost fields', () => {
    // 값을 싣지 않은 예전 응답(undefined)은 미상 선언이 아니다. 그 폴백은 유지한다.
    expect(deriveCostSummary({ pnl: 100, fees: 7, funding: 3 }))
        .toEqual({ funding: 3, totalCosts: 10, netPnl: 90 });
});

it('does not derive a total when only funding is unknown', () => {
    expect(deriveCostSummary({ pnl: 100, fees: 7, funding: null }))
        .toEqual({ funding: null, totalCosts: null, netPnl: null });
});
