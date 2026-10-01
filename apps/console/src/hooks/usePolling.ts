import { useEffect } from 'react';

/**
 * Completion-based polling hook.
 * Schedules next poll only after the previous one completes,
 * preventing request accumulation when servers are slow.
 */
export function usePolling(
    callback: () => Promise<void>,
    intervalMs: number,
    enabled: boolean = true,
    immediate: boolean = false,
) {
    useEffect(() => {
        if (!enabled) return;
        let stopped = false;
        let timeoutId: ReturnType<typeof setTimeout>;

        const poll = async () => {
            if (stopped) return;
            await callback();
            if (!stopped) {
                timeoutId = setTimeout(poll, intervalMs);
            }
        };

        if (immediate) {
            // Give a same-tick cleanup (including StrictMode's mount replay) a
            // chance to cancel before the request reaches the server.
            timeoutId = setTimeout(poll, 0);
        } else {
            timeoutId = setTimeout(poll, intervalMs);
        }
        return () => { stopped = true; clearTimeout(timeoutId); };
    }, [callback, intervalMs, enabled, immediate]);
}
