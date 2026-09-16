const EXCHANGE_BG: Record<string, string> = {
    binance: 'bg-white',
    bybit: 'bg-black',
};

/** Returns the brand-tinted background class for icon wrapper. */
export function getExchangeBgClass(exchange: string): string {
    const name = exchange.toLowerCase();
    for (const [key, cls] of Object.entries(EXCHANGE_BG)) {
        if (name.includes(key)) return cls;
    }
    return 'bg-blue-500/10';
}
