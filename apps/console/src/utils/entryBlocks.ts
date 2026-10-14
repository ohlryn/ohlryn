import type { EntryBlock } from '../types';

/** Whether `block` holds back this strategy's entries on this symbol, as the run decides it. */
export const blockCovers = (block: EntryBlock, strategyId: string, symbol: string, operator = false): boolean => {
    if (operator && !block.include_operator) return false;
    if (block.scope === 'bot') return true;
    if (block.scope === 'instrument') return block.target === symbol;
    return block.target === strategyId;
};

export const activeBlocks = (blocks: EntryBlock[] | undefined, strategyId: string, symbol: string, operator = false) =>
    (blocks ?? []).filter(block => block.status === 'active' && blockCovers(block, strategyId, symbol, operator));
