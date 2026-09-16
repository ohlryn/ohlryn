export interface CostSummary {
    funding: number | null;
    totalCosts: number | null;
    netPnl: number | null;
}

/**
 * Derive cost / net-PnL display values from a performance or trade payload.
 *
 * Backend-provided `totalCosts` / `netPnl` are used when present; older responses
 * that predate the cost ledger fall back to client-side computation. Sign
 * convention: positive = paid (a cost), negative = received (a credit).
 *
 * `null` and `undefined` are different answers and must not be merged. A `null`
 * is the ledger saying this cost is not established yet; `undefined` is an older
 * response that never carried the field. `??` cannot tell them apart, so it is
 * not used on these inputs -- deriving over a `null` turns "unknown" into a
 * confident number, and 0 is an active claim that nothing was paid.
 */
export function deriveCostSummary(input: {
    pnl: number | null | undefined;
    fees: number | null | undefined;
    funding: number | null | undefined;
    totalCosts?: number | null;
    netPnl?: number | null;
}): CostSummary {
    const funding = input.funding === null ? null : input.funding ?? 0;
    const fees = input.fees === null ? null : input.fees ?? 0;
    const derivedCosts = fees === null || funding === null ? null : fees + funding;
    const totalCosts = input.totalCosts !== undefined ? input.totalCosts : derivedCosts;
    const derivedNet = totalCosts === null ? null : (input.pnl ?? 0) - totalCosts;
    const netPnl = input.netPnl !== undefined ? input.netPnl : derivedNet;
    return { funding, totalCosts, netPnl };
}

/** Color a signed cost: received credit (<= 0) green, paid (> 0) yellow. */
export function costColorClass(value: number | null): string {
    if (value === null) return 'text-gray-500';
    return value <= 0 ? 'text-green-400' : 'text-yellow-400';
}
