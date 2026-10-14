import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';

/**
 * A new order is confirmed before it goes: a click can be a slip. An order
 * already resting that is dragged is the opposite case -- the intent is plain
 * -- so it is applied at once and offered back with Undo instead.
 */
export function useConfirm() {
    const [pending, setPending] = useState<{ body: ReactNode; label: string; action: () => void } | null>(null);
    const ask = useCallback((body: ReactNode, action: () => void, label = 'Place order') => setPending({ body, action, label }), []);
    useEffect(() => {
        if (!pending) return;
        const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setPending(null); };
        window.addEventListener('keydown', onKey);
        return () => window.removeEventListener('keydown', onKey);
    }, [pending]);
    const element = pending ? (
        <div role="dialog" aria-label="Confirm" className="fixed left-1/2 -translate-x-1/2 bottom-6 z-[60] flex items-center gap-3 rounded-xl border border-violet-500/40 bg-surface-elevated px-4 py-3 text-sm text-gray-200 shadow-card-hover">
            <span>{pending.body}</span>
            <button
                type="button"
                onClick={() => { const { action } = pending; setPending(null); action(); }}
                className="px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold"
            >
                {pending.label}
            </button>
            <button type="button" onClick={() => setPending(null)} className="px-3 py-1.5 rounded-lg text-xs text-gray-400 hover:text-white">
                Cancel
            </button>
        </div>
    ) : null;
    return { ask, element };
}

export interface ToastAction { label: string; run: () => void }

/** One message near the chart, with at most a couple of actions (Undo). */
export function useToast() {
    const [toast, setToast] = useState<{ body: ReactNode; actions: ToastAction[]; tone: 'info' | 'bad' } | null>(null);
    const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
    const show = useCallback((body: ReactNode, actions: ToastAction[] = [], tone: 'info' | 'bad' = 'info', ms = 6000) => {
        if (timer.current) clearTimeout(timer.current);
        setToast({ body, actions, tone });
        if (ms) timer.current = setTimeout(() => setToast(null), ms);
    }, []);
    useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);
    const element = toast ? (
        <div role="status" className={`absolute left-1/2 -translate-x-1/2 bottom-12 z-30 flex items-center gap-3 text-xs px-3 py-2 rounded-lg border shadow-card ${toast.tone === 'bad' ? 'bg-red-500/15 text-red-200 border-red-500/30' : 'bg-surface-elevated border-border text-gray-200'}`}>
            <span>{toast.body}</span>
            {toast.actions.map(action => (
                <button key={action.label} type="button" onClick={() => { setToast(null); action.run(); }} className="px-2 py-0.5 rounded text-blue-300 hover:text-white">
                    {action.label}
                </button>
            ))}
        </div>
    ) : null;
    return { show, element };
}
