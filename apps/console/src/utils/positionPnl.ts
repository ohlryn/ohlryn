import type { Position } from '../types';

/**
 * A holding whose ledger quantity the account does not hold (a split the
 * ledger has not been told of) has no unrealized result: priced off the
 * ledger it would be one nobody made. The server sends it as null.
 */
export const PNL_MISMATCH_LABEL = 'Qty mismatch';
export const PNL_MISMATCH_TITLE = "The ledger's quantity differs from the account's, so no result is computed";

/**
 * A holding restated to the account's count after the ledger and the account
 * disagreed: the money paid was kept, so its average price -- and the result
 * priced from it -- is an estimate from then.
 */
export const COST_ESTIMATED_LABEL = 'est. cost';
export const COST_ESTIMATED_TITLE = 'Restated to the account\'s quantity after a mismatch; the cost is estimated';

export const costEstimated = (pos: Pick<Position, 'cost_basis'>): boolean =>
    pos.cost_basis === 'estimated_after_mismatch';

export const hasPnl = (
    pos: Pick<Position, 'unrealized_pnl' | 'unrealized_pnl_pct'>,
): pos is { unrealized_pnl: number; unrealized_pnl_pct: number } =>
    pos.unrealized_pnl != null && pos.unrealized_pnl_pct != null;
