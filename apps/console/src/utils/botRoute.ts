type BotIdentity = { connectionId: string; pair: string; config_name: string };

export const botDetailRoute = (bot: BotIdentity): string =>
    `/bot/${bot.connectionId}/${encodeURIComponent(bot.pair)}?config=${encodeURIComponent(bot.config_name)}`;
