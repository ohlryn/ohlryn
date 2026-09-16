/** ref_data_end로부터 경과 시간을 포맷하고 색상 클래스를 반환한다. */
export function formatRefAge(refDataEnd: string | null | undefined): { text: string; colorClass: string } | null {
    if (!refDataEnd) return null;
    const ageMs = Date.now() - new Date(refDataEnd).getTime();
    if (ageMs < 0) return { text: 'now', colorClass: 'text-green-500' };
    const hours = ageMs / (1000 * 60 * 60);

    if (hours < 1) return { text: `${Math.max(1, Math.round(hours * 60))}m`, colorClass: 'text-green-500' };
    if (hours < 12) return { text: `${Math.round(hours)}h`, colorClass: 'text-yellow-500' };
    return { text: `${Math.round(hours)}h`, colorClass: 'text-red-500' };
}

/** MDD% 값에 따른 상태 색상 클래스. */
export function mddColorClass(state: 'normal' | 'defensive' | 'blocked' | 'disabled' | 'unavailable'): string {
    switch (state) {
        case 'disabled':
        case 'unavailable': return 'text-gray-400';
        case 'normal': return 'text-green-400';
        case 'defensive': return 'text-yellow-400';
        case 'blocked': return 'text-red-400';
    }
}
