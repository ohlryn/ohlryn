/**
 * Why a bot URL cannot be registered, or `null` when it can.
 *
 * The scheme is the part that cannot be guessed. Without it a base URL is a
 * *relative* path: `127.0.0.1:8010/api/v1/bots` resolves against this page's
 * own origin, the request never reaches a bot, and the SPA fallback answers it
 * with `index.html` — a 200 that reads as a working connection.
 *
 * Nor is it filled in. Defaulting to `http` would put this console's Basic
 * credentials on the wire in cleartext for any host that is not loopback, and
 * a convenience that silently downgrades transport security is not a
 * convenience. The server holds the same line for the origins it accepts.
 */
export const rejectBadBotUrl = (value: string): string | null => {
    const raw = value.trim();
    if (!raw) return 'Enter the bot URL, including http:// or https://.';

    let parsed: URL;
    try {
        parsed = new URL(raw);
    } catch {
        return `"${raw}" is not a URL. Include the scheme, as in http://127.0.0.1:8010.`;
    }

    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
        return `"${parsed.protocol}" is not a bot URL scheme. Use http:// or https://.`;
    }
    if (parsed.username || parsed.password) {
        return 'Put the username and password in the fields below, not in the URL.';
    }
    if (parsed.search || parsed.hash) {
        return 'A bot URL is a host, without a query or fragment.';
    }
    return null;
};
