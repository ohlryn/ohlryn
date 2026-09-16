import type { LineWidth } from 'lightweight-charts';

/**
 * time 오름차순 정렬 + 중복 time 제거(마지막 값 유지).
 *
 * lightweight-charts의 setData는 strictly ascending을 요구해 중복 timestamp 1개만
 * 있어도 assertion 크래시한다. 서버가 non-ns 해상도로 timestamp를 붕괴시키거나
 * analyzed df에 중복 date 행이 생기는 경우에 대한 프론트 경계 방어.
 * 마지막 값 유지는 백엔드 dedupe(keep="last")와 의미를 맞춘 것.
 */
export function dedupeByTime<T extends { time: number }>(data: T[]): T[] {
    const byTime = new Map<number, T>();
    for (const p of [...data].sort((a, b) => a.time - b.time)) {
        byTime.set(p.time, p); // 같은 time이면 나중 값이 덮어씀 = keep last
    }
    return [...byTime.values()];
}

export const toLineWidth = (width?: number): LineWidth => {
    const normalized = Math.round(width ?? 1);
    if (normalized <= 1) return 1;
    if (normalized >= 4) return 4;
    return normalized as LineWidth;
};
