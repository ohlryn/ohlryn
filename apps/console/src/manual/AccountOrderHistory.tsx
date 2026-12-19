import { useEffect, useRef, useState } from 'react';
import type { getAccountOrderPage } from '../services/api';
import type { AccountOrderObservation } from '../types';
import type { BotConnection } from '../store/connectionStore';
import { getErrorMessage } from '../utils/errors';
import { AccountOrders } from './AccountOrders';

export function AccountOrderHistory({connection, latest, readPage}: {connection: BotConnection; latest: AccountOrderObservation[]; readPage: typeof getAccountOrderPage}) {
    const [rows, setRows] = useState<AccountOrderObservation[]>([]);
    const [cursor, setCursor] = useState<string | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [ready, setReady] = useState(false);
    const locked = useRef(false);
    const request = useRef<AbortController | null>(null);
    const load = async (after?: string) => {
        if (locked.current) return;
        locked.current = true;
        setBusy(true);
        setError(null);
        const controller = new AbortController();
        request.current = controller;
        try {
            const page = await readPage(connection, after, controller.signal);
            if (controller.signal.aborted) return;
            setRows(current => {
                const merged = new Map((after ? current : []).map(row => [`${row.instrument_id}:${row.order_family}:${row.venue_order_id}`, row]));
                page.orders.forEach(row => merged.set(`${row.instrument_id}:${row.order_family}:${row.venue_order_id}`, row));
                return [...merged.values()];
            });
            setCursor(page.next_cursor);
            setReady(page.status === 'ready');
        } catch (failure) {
            if (!controller.signal.aborted) setError(getErrorMessage(failure, 'Order history unavailable.'));
        } finally {
            if (request.current === controller) {
                locked.current = false;
                setBusy(false);
            }
        }
    };
    useEffect(() => {
        void load();
        return () => {
            request.current?.abort();
            request.current = null;
            locked.current = false;
        };
        // A connection is keyed by the parent; pages remain while live data polls.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);
    const live = new Map(latest.map(row => [`${row.instrument_id}:${row.order_family}:${row.venue_order_id}`, row]));
    const current = rows.map(row => live.get(`${row.instrument_id}:${row.order_family}:${row.venue_order_id}`) ?? row);
    return <section aria-label="Recorded order history">
        <p className="px-3 py-2 text-xs text-gray-500">Recorded orders and states, including external entries and conditional parents. Executions and closed positions are shown separately.</p>
        <AccountOrders orders={current} errors={{}} history />
        {error && <p role="alert" className="px-3 py-2 text-sm text-red-400">{error} <button type="button" disabled={busy} onClick={() => void load(cursor ?? undefined)} className="text-blue-300">Retry history</button></p>}
        <div className="flex items-center gap-3 px-3 py-3 text-xs text-gray-500">
            {busy ? <span role="status">Loading order history…</span> : cursor ? <button type="button" onClick={() => void load(cursor)} className="rounded border border-border-subtle px-3 py-1.5 text-blue-300">Load older orders</button> : ready ? <span>All recorded orders loaded</span> : !error ? <span>Order history not recorded</span> : null}
            <span>{rows.length} loaded</span>
        </div>
    </section>;
}
