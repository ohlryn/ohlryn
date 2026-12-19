import { getErrorMessage, isAbortError } from './errors';

export interface QueryStatus {
    pending: boolean;
    lastSuccess?: number;
    error?: string;
}

export async function readQuery<T>(
    read: () => Promise<T>,
    previous: QueryStatus | undefined,
    publish: (status: QueryStatus, result?: { value: T }) => void,
    signal?: AbortSignal,
): Promise<void> {
    if (signal?.aborted) return;
    publish({ ...previous, pending: true });
    try {
        const value = await read();
        if (signal?.aborted) {
            publish({ ...previous, pending: false });
            return;
        }
        publish({ pending: false, lastSuccess: Date.now() }, { value });
    } catch (error) {
        publish({
            ...previous,
            pending: false,
            ...(signal?.aborted || isAbortError(error) ? {} : { error: getErrorMessage(error, 'Request failed') }),
        });
    }
}
