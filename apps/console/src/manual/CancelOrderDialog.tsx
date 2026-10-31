import { useRef, useState } from 'react';
import { fmt, qty } from './model';

export interface CancelReview {
    key: string;
    instrument: string;
    type: string;
    side: string;
    quantity: number | null;
    price: number | null;
    identity: string;
    label: string;
    confirm: () => Promise<string | null>;
}

/** An X requests a review; only the second, explicit click sends one cancel. */
export function CancelOrderDialog({target, onClose}: {target: CancelReview; onClose: () => void}) {
    const locked = useRef(false);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const submit = async () => {
        if (locked.current) return;
        locked.current = true;
        setBusy(true);
        setError(null);
        try {
            const failure = await target.confirm();
            if (failure) setError(failure);
            else onClose();
        } catch {
            setError('Cancellation could not be confirmed. Refresh and review the order.');
        } finally {
            locked.current = false;
            setBusy(false);
        }
    };
    return <div className="fixed inset-0 z-[70] grid place-items-center bg-black/60 p-4">
        <section role="dialog" aria-modal="true" aria-label="Confirm" className="w-full max-w-md rounded-xl border border-border-subtle bg-surface-elevated p-5 shadow-card-hover">
            <h2 className="text-base font-semibold text-gray-100">Cancel {target.instrument} {target.type}?</h2>
            <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm text-gray-400">
                <dt>Instrument</dt><dd className="text-gray-100">{target.instrument}</dd>
                <dt>Order type</dt><dd>{target.type}</dd>
                <dt>Direction</dt><dd>{target.side.toUpperCase()}</dd>
                <dt>Remaining quantity</dt><dd>{target.quantity == null ? 'Account full · quantity not fixed' : qty(target.quantity)}</dd>
                <dt>Limit / TP / SL price</dt><dd>{target.price == null ? 'Market' : fmt(target.price, 8)}</dd>
                <dt>Selected order</dt><dd className="break-all font-mono text-xs">{target.identity}</dd>
            </dl>
            <p className="mt-4 text-xs text-gray-500">Only this selected order will be cancelled. This does not close the position or cancel other orders.</p>
            {error && <p role="alert" className="mt-3 text-sm text-red-400">{error}</p>}
            <div className="mt-5 flex justify-end gap-3">
                <button type="button" disabled={busy} onClick={onClose} className="rounded px-3 py-2 text-sm text-gray-400 disabled:opacity-50">Back</button>
                <button type="button" disabled={busy} onClick={() => void submit()} className="rounded bg-red-600 px-3 py-2 text-sm text-white disabled:opacity-50">{busy ? 'Cancelling…' : target.label}</button>
            </div>
        </section>
    </div>;
}
