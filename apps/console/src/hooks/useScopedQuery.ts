import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import type { BotConnection } from '../store/connectionStore';
import { readQuery, type QueryStatus } from '../utils/queryStatus';

interface Snapshot<T> {
    owner: BotConnection;
    scope?: string;
    status: QueryStatus;
    value?: T;
}

export function useScopedQuery<T>(
    owner: BotConnection | undefined,
    read: (owner: BotConnection, signal: AbortSignal) => Promise<T>,
    scope?: string,
) {
    const [snapshot, setSnapshot] = useState<Snapshot<T>>();
    const latest = useRef<Snapshot<T> | undefined>(undefined);
    const active = useRef<AbortController | undefined>(undefined);

    const mounted = useRef<{ owner?: BotConnection; scope?: string } | undefined>(undefined);
    useLayoutEffect(() => {
        mounted.current = { owner, scope };
        return () => {
            mounted.current = undefined;
            active.current?.abort();
            active.current = undefined;
            latest.current = undefined;
        };
    }, [owner, scope]);

    const refresh = useCallback(async () => {
        if (!owner || mounted.current?.owner !== owner || mounted.current.scope !== scope) return;
        active.current?.abort();
        const controller = new AbortController();
        active.current = controller;
        const previous = latest.current?.owner === owner ? latest.current : undefined;
        await readQuery(
            () => read(owner, controller.signal),
            previous?.status,
            (status, result) => {
                if (active.current !== controller) return;
                const next = { owner, scope, status, value: result ? result.value : previous?.value };
                latest.current = next;
                setSnapshot(next);
            },
            controller.signal,
        );
    }, [owner, read, scope]);

    const update = useCallback((apply: (value: T) => T) => {
        const current = latest.current;
        if (!current || current.owner !== owner || current.scope !== scope || current.value === undefined) return;
        const next = { ...current, value: apply(current.value) };
        latest.current = next;
        setSnapshot(next);
    }, [owner, scope]);

    const current = snapshot?.owner === owner && snapshot?.scope === scope ? snapshot : undefined;
    return { value: current?.value, status: current?.status, refresh, update };
}
