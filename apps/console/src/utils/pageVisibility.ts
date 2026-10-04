/** Whether the tab is on screen. Without a document (SSR, tests) it counts as visible. */
export function isPageVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState !== 'hidden';
}

/** Calls `listener` whenever the tab is hidden or shown. Returns the unsubscribe. */
export function onPageVisibilityChange(listener: (visible: boolean) => void): () => void {
    if (typeof document === 'undefined') return () => {};
    const handle = () => listener(isPageVisible());
    document.addEventListener('visibilitychange', handle);
    return () => document.removeEventListener('visibilitychange', handle);
}

/**
 * Completion-based polling that only runs while the tab is visible.
 *
 * The next poll is scheduled after the previous one completes, so a slow server
 * never accumulates requests. A hidden tab schedules nothing; when it becomes
 * visible again one poll runs at once and the normal cadence resumes. A poll
 * already in flight when the tab is hidden is left to finish.
 *
 * Every poller in the console goes through here, so the visibility rule is
 * written once. Returns the stop function.
 */
export function startVisiblePolling(
    callback: () => Promise<void>,
    intervalMs: number | (() => number),
    immediate: boolean = false,
): () => void {
    const nextDelay = () => (typeof intervalMs === 'function' ? intervalMs() : intervalMs);
    let stopped = false;
    let inFlight = false;
    let timeoutId: ReturnType<typeof setTimeout> | undefined;

    const schedule = (delayMs: number) => {
        clearTimeout(timeoutId);
        timeoutId = isPageVisible() ? setTimeout(poll, delayMs) : undefined;
    };

    const poll = async () => {
        if (stopped || inFlight) return;
        inFlight = true;
        try {
            await callback();
        } finally {
            inFlight = false;
        }
        if (!stopped) schedule(nextDelay());
    };

    const unsubscribe = onPageVisibilityChange(visible => {
        if (stopped) return;
        if (!visible) {
            clearTimeout(timeoutId);
            timeoutId = undefined;
        } else if (!inFlight) {
            // A zero-delay timer, not a direct call: it stays cancellable.
            schedule(0);
        }
    });

    // A same-tick cleanup (including StrictMode's mount replay) gets a chance to
    // cancel an immediate poll before the request reaches the server.
    schedule(immediate ? 0 : nextDelay());

    return () => {
        stopped = true;
        clearTimeout(timeoutId);
        unsubscribe();
    };
}
