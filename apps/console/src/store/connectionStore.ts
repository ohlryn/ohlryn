import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import { invalidateApiCache } from '../services/api';

export interface BotConnection {
    id: string;
    name: string;
    url: string;
    username?: string;
    password?: string;
}

interface ConnectionState {
    connections: BotConnection[];
    addConnection: (connection: Omit<BotConnection, 'id'>) => void;
    removeConnection: (id: string) => void;
    updateConnection: (id: string, connection: Partial<BotConnection>) => void;
}

export const useConnectionStore = create<ConnectionState>()(
    persist(
        (set) => ({
            connections: [],
            addConnection: (connection) => set((state) => ({
                connections: [...state.connections, { ...connection, id: Date.now().toString() }]
            })),
            removeConnection: (id) => {
                invalidateApiCache(id);
                set((state) => ({
                    connections: state.connections.filter((c) => c.id !== id)
                }));
            },
            updateConnection: (id, update) => {
                invalidateApiCache(id);
                set((state) => ({
                    connections: state.connections.map((c) => (c.id === id ? { ...c, ...update } : c))
                }));
            },
        }),
        {
            name: 'bot-connections',
        }
    )
);
