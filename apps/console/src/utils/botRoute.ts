type BotIdentity = { connectionId: string; pair: string; config_name: string };

export const botDetailRoute = (bot: BotIdentity): string =>
    `/bot/${bot.connectionId}/${encodeURIComponent(bot.pair)}?config=${encodeURIComponent(bot.config_name)}`;

export const detailKey = (connectionId: string, pair: string, configName?: string) =>
    `${connectionId}\u0000${pair}\u0000${configName ?? ''}`;
