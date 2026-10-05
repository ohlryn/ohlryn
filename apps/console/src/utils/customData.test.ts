import { describe, it, expect } from 'vitest';
import { getStrategyEntries, SYSTEM_KEYS, riskPctColorClass, formatRiskPct, riskPctOf } from './customData';

describe('getStrategyEntries', () => {
    it('undefined 입력 시 빈 배열을 반환한다', () => {
        expect(getStrategyEntries(undefined)).toEqual([]);
    });

    it('빈 객체 입력 시 빈 배열을 반환한다', () => {
        expect(getStrategyEntries({})).toEqual([]);
    });

    it('시스템 키만 있으면 빈 배열을 반환한다', () => {
        const data = { risk_pct: 0.01, risk_scale: 0.5, enter_tag: 'breakout', grid_entries: [] };
        expect(getStrategyEntries(data)).toEqual([]);
    });

    it('전략 데이터만 있으면 모두 반환한다', () => {
        const data = { adjust_cnt: 2, half_position: true };
        const result = getStrategyEntries(data);
        expect(result).toEqual([['adjust_cnt', 2], ['half_position', true]]);
    });

    it('시스템 키와 전략 데이터가 혼합되면 전략 데이터만 반환한다', () => {
        const data = { risk_pct: 0.015, risk_scale: 0.5, adjust_cnt: 3, capital: 10000 };
        const result = getStrategyEntries(data);
        expect(result).toEqual([['adjust_cnt', 3], ['capital', 10000]]);
    });
});

describe('SYSTEM_KEYS', () => {
    it('모든 시스템 키가 포함되어 있다', () => {
        // 시스템 키 목록이 변경되면 이 테스트가 감지
        expect(SYSTEM_KEYS).toContain('risk_pct');
        expect(SYSTEM_KEYS).toContain('risk_scale');
        expect(SYSTEM_KEYS).toContain('enter_tag');
        expect(SYSTEM_KEYS).toContain('exit_tag');
        expect(SYSTEM_KEYS).toContain('grid_entries');
    });
});

describe('riskPctColorClass', () => {
    it('≤1%이면 회색을 반환한다', () => {
        expect(riskPctColorClass(0.005)).toBe('text-gray-400');
        expect(riskPctColorClass(0.01)).toBe('text-gray-400');
    });

    it('1~2%이면 노란색을 반환한다', () => {
        expect(riskPctColorClass(0.015)).toBe('text-yellow-400');
        expect(riskPctColorClass(0.02)).toBe('text-yellow-400');
    });

    it('>2%이면 빨간색을 반환한다', () => {
        expect(riskPctColorClass(0.025)).toBe('text-red-400');
    });
});

describe('formatRiskPct', () => {
    it('소수를 퍼센트 문자열로 변환한다', () => {
        expect(formatRiskPct(0.015)).toBe('1.50%');
        expect(formatRiskPct(0.001)).toBe('0.10%');
        expect(formatRiskPct(0.03)).toBe('3.00%');
    });
});

describe('riskPctOf', () => {
    it('서버가 계산한 risk_pct를 쓴다', () => {
        expect(riskPctOf({ risk_pct: 0.0099, custom_data: { risk_pct: 0.5 } })).toBe(0.0099);
    });

    it('서버가 null이면 리스크가 없는 것이고, 남아 있는 custom_data 값을 쓰지 않는다', () => {
        expect(riskPctOf({ risk_pct: null, custom_data: { risk_pct: 0.5 } })).toBeUndefined();
    });

    it('risk_pct를 내려주지 않는 이전 엔진 응답은 custom_data 값을 쓴다', () => {
        expect(riskPctOf({ custom_data: { risk_pct: 0.012 } })).toBe(0.012);
        expect(riskPctOf({})).toBeUndefined();
    });
});
