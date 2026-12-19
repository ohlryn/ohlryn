/** How the screen counts and labels amounts for one connection. */
export interface Venue {
    /** The unit to print beside an amount; empty while a cash account's is not yet read. */
    unit: string;
    /** No margin: leverage, funding, margin and short inputs mean nothing here. */
    cashAccount: boolean;
}

/**
 * What a connection answers before it says anything, and what a server that
 * predates `/venue` keeps answering: the margin venue this screen was written
 * for, counting in USDT. A crypto bot therefore reads exactly as it always did.
 */
export const DEFAULT_VENUE: Venue = { unit: 'USDT', cashAccount: false };
