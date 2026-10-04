interface Shared<T> {
    promise: Promise<T>;
    controller: AbortController;
    waiters: number;
}

const shared = new Map<string, Shared<unknown>>();

export interface ShareOptions {
    /** Cancels this caller's wait. The request itself goes on while another caller still waits. */
    signal?: AbortSignal;
    /**
     * Start a new request even when one is in flight, and let later callers join
     * that one. For a read that must see a change made after the in-flight
     * request started: it answers from before the change.
     */
    fresh?: boolean;
}

function abortError(): DOMException {
    return new DOMException('The operation was aborted.', 'AbortError');
}

/**
 * One network request for every caller that asks for `key` while it is in flight.
 *
 * Callers that arrive later get the same answer, or the same failure. Each keeps
 * its own `signal`: aborting one rejects only that caller, and the request is
 * aborted only when every caller has given up. The entry is dropped when the
 * request settles, so this shares a request in flight and never caches an answer.
 */
export function shareInFlight<T>(
    key: string,
    request: (signal: AbortSignal) => Promise<T>,
    { signal, fresh = false }: ShareOptions = {},
): Promise<T> {
    if (signal?.aborted) return Promise.reject(abortError());

    let entry = shared.get(key) as Shared<T> | undefined;
    if (!entry || fresh) {
        const controller = new AbortController();
        const created: Shared<T> = { controller, waiters: 0, promise: Promise.resolve(undefined as T) };
        created.promise = request(controller.signal).finally(() => {
            if (shared.get(key) === created) shared.delete(key);
        });
        // With every waiter gone nobody reads a rejection from an aborted request.
        created.promise.catch(() => {});
        shared.set(key, created);
        entry = created;
    }

    const joined = entry;
    joined.waiters++;
    return new Promise<T>((resolve, reject) => {
        let waiting = true;
        const leave = () => {
            if (!waiting) return false;
            waiting = false;
            signal?.removeEventListener('abort', onAbort);
            joined.waiters--;
            return true;
        };
        const onAbort = () => {
            if (!leave()) return;
            if (joined.waiters === 0) {
                joined.controller.abort();
                if (shared.get(key) === joined) shared.delete(key);
            }
            reject(abortError());
        };
        signal?.addEventListener('abort', onAbort, { once: true });
        joined.promise.then(
            value => { if (leave()) resolve(value); },
            error => { if (leave()) reject(error); },
        );
    });
}
