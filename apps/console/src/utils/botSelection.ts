export const botKey = (bot: { pair: string; config_name: string }) => `${bot.pair}::${bot.config_name}`;

const hasTaggedPositionForPair = (positions: { pair: string; strategy_id?: string | null }[], pair: string) =>
    positions.some(p => p.pair === pair && p.strategy_id);

export const positionForStrategy = <T extends { pair: string; strategy_id?: string | null }>(
    positions: T[],
    pair: string,
    configName?: string,
): T | null => {
    const pairHasTagged = hasTaggedPositionForPair(positions, pair);
    return positions.find(p => {
        if (p.pair !== pair) return false;
        if (!configName || !pairHasTagged) return true;
        return p.strategy_id === configName;
    }) ?? null;
};
