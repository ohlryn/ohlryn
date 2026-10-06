export function formatSlippage(
    amount: number | null,
    availability: 'available' | 'partial' | 'unavailable' | undefined,
    decimals: number,
): string {
    if (availability === 'partial') return 'Partial measurement';
    return availability === 'available' && amount != null ? amount.toFixed(decimals) : 'Unavailable';
}
