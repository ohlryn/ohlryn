import { useEffect } from 'react';
import { startVisiblePolling } from '../utils/pageVisibility';

/**
 * Completion-based polling hook that pauses while the tab is hidden.
 * Schedules next poll only after the previous one completes,
 * preventing request accumulation when servers are slow. When the tab
 * becomes visible again it polls once right away, then keeps the interval.
 */
export function usePolling(
    callback: () => Promise<void>,
    intervalMs: number,
    enabled: boolean = true,
    immediate: boolean = false,
) {
    useEffect(() => {
        if (!enabled) return;
        return startVisiblePolling(callback, intervalMs, immediate);
    }, [callback, intervalMs, enabled, immediate]);
}
