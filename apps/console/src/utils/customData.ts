/** 엔진/모델이 자동으로 설정하는 custom_data 키. UI에서 별도 포맷팅으로 표시하며 Custom Data 섹션에서 제외. */
export const SYSTEM_KEYS = new Set([
    'risk_pct', 'risk_scale',           // 엔진: 리스크 관리
    'enter_tag', 'exit_tag',            // Trade 모델 + LivePM: 진입/청산 태그
    'grid_entries',                     // 엔진: 그리드 주문 (Grid 탭에서 표시)
]);

/** custom_data에서 시스템 키를 제외한 전략 고유 데이터만 반환 */
export function getStrategyEntries(customData?: Record<string, unknown>): [string, unknown][] {
    if (!customData) return [];
    return Object.entries(customData).filter(([key]) => !SYSTEM_KEYS.has(key));
}

/** risk_pct 값에 따른 색상 클래스 반환 (≤1% 회색, 1-2% 노란색, >2% 빨간색) */
export function riskPctColorClass(value: number): string {
    if (value > 0.02) return 'text-red-400';
    if (value > 0.01) return 'text-yellow-400';
    return 'text-gray-400';
}

/** risk_pct를 퍼센트 문자열로 포맷 (예: "1.50%") */
export function formatRiskPct(value: number): string {
    return `${(value * 100).toFixed(2)}%`;
}
