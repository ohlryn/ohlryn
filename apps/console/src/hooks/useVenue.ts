import { useEffect } from 'react';
import { useParams } from 'react-router-dom';
import { create } from 'zustand';
import { getVenue } from '../services/api';
import { useConnectionStore, type BotConnection } from '../store/connectionStore';
import type { VenueFacts } from '../types';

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
const UNKNOWN: Venue = { unit: 'USDT', cashAccount: false };

interface VenueState {
    facts: Record<string, VenueFacts>;
    loading: Record<string, boolean>;
    /** Connections whose server has no `/venue` at all: asked once, never again. */
    absent: Record<string, boolean>;
    load: (connection: BotConnection) => Promise<void>;
}

const RETRY_MS = 30_000;

export const useVenueStore = create<VenueState>()((set, get) => ({
    facts: {},
    loading: {},
    absent: {},
    load: async (connection) => {
        const connectionId = connection.id;
        if (get().loading[connectionId]) return;
        set(state => ({ loading: { ...state.loading, [connectionId]: true } }));
        try {
            const facts = await getVenue(connection);
            set(state => ({ facts: { ...state.facts, [connectionId]: facts } }));
        } catch (error) {
            // Unknown stays unknown: the screen keeps the margin-venue reading.
            // A server that predates the route answers 404 for good, so it is
            // not asked every half minute for the life of the page.
            const status = (error as { response?: { status?: number } } | null)?.response?.status;
            if (status === 404) set(state => ({ absent: { ...state.absent, [connectionId]: true } }));
        } finally {
            set(state => ({ loading: { ...state.loading, [connectionId]: false } }));
        }
    },
}));

export function venueOf(facts: VenueFacts | undefined): Venue {
    if (!facts) return UNKNOWN;
    return {
        unit: facts.currency ?? (facts.cash_account ? '' : UNKNOWN.unit),
        cashAccount: facts.cash_account,
    };
}

/**
 * The venue behind a connection: the one named, or the one in the route.
 *
 * Asked once, and again every half minute only while the currency is still
 * unread -- a settlement currency does not change, so there is nothing to poll.
 */
export function useVenue(connectionId?: string): Venue {
    const routed = useParams<{ connectionId?: string }>().connectionId;
    const id = connectionId ?? routed;
    const connection = useConnectionStore(state => state.connections.find(c => c.id === id));
    const facts = useVenueStore(state => (id ? state.facts[id] : undefined));
    const load = useVenueStore(state => state.load);
    const absent = useVenueStore(state => (id ? state.absent[id] === true : false));
    const settled = facts?.currency != null || absent;
    useEffect(() => {
        if (!connection || settled) return;
        void load(connection);
        const timer = setInterval(() => void load(connection), RETRY_MS);
        return () => clearInterval(timer);
    }, [connection, settled, load]);
    return venueOf(facts);
}
