import { create } from 'zustand';
import { persist } from 'zustand/middleware';

interface BotPreferencesState {
    // connectionId -> ordered pair list (bot sidebar)
    botOrder: Record<string, string[]>;
    // ordered connection ID list (dashboard)
    connectionOrder: string[];
    // last selected connection ID (persists across navigation)
    lastConnectionId: string | null;

    setBotOrder: (connectionId: string, orderedPairs: string[]) => void;
    setConnectionOrder: (orderedIds: string[]) => void;
    setLastConnectionId: (id: string) => void;
}

export const useBotPreferencesStore = create<BotPreferencesState>()(
    persist(
        (set) => ({
            botOrder: {},
            connectionOrder: [],
            lastConnectionId: null,

            setBotOrder: (connectionId, orderedPairs) =>
                set((state) => ({
                    botOrder: { ...state.botOrder, [connectionId]: orderedPairs },
                })),

            setConnectionOrder: (orderedIds) =>
                set({ connectionOrder: orderedIds }),

            setLastConnectionId: (id) =>
                set({ lastConnectionId: id }),
        }),
        {
            name: 'bot-preferences',
            version: 2,
            migrate: () => ({ botOrder: {}, connectionOrder: [], lastConnectionId: null }),
        }
    )
);
