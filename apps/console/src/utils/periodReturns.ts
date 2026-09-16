export interface PeriodPnl {
    /** 기간 키 (예: "2025-01", "2025-W03", "2025-01-15"). 사전식 정렬 = 시간순. */
    period: string;
    /** 해당 기간의 표시 모드(net/gross) 적용된 실현 PnL. */
    pnl: number;
}

/**
 * 기간별 수익률(%)을 "월초(기간초) 자본 대비"로 정규화한다.
 *
 * 기존 구현은 모든 기간을 같은 고정 초기자본으로 나눠, 자본이 성장하면 한 달 수익률이
 * 100%를 초과하는 등 리포트 월간 수익률과 의미가 어긋났다. 여기서는 각 기간의 분모를
 * `초기자본 + 직전 기간까지 누적 실현 PnL`(= 그 기간 시작 시점 자본)로 잡아 리포트의
 * 월초 대비 수익률과 의미를 맞춘다.
 *
 * period는 사전식 정렬이 시간순과 일치하는 포맷("%Y-%m" 등)이라 정렬로 누적 순서를 보장한다.
 * 분모가 0 이하인 기간은 null(표시 시 "-")을 반환한다.
 *
 * @returns period → 수익률(%) 또는 null 의 Map
 */
export function periodReturnPcts(periods: PeriodPnl[], effectiveInitial: number): Map<string, number | null> {
    const result = new Map<string, number | null>();
    const chronological = [...periods].sort((a, b) => a.period.localeCompare(b.period));
    let base = effectiveInitial;
    for (const { period, pnl } of chronological) {
        result.set(period, base > 0 ? (pnl / base) * 100 : null);
        base += pnl;
    }
    return result;
}
