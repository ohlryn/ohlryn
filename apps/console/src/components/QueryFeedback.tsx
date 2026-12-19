import type { QueryStatus } from '../utils/queryStatus';

export function QueryFeedback({ label, status }: { label: string; status?: QueryStatus }) {
    const lastSuccess = status?.lastSuccess === undefined ? undefined : new Date(status.lastSuccess);
    return (
        <div className={`px-3 py-1 text-xs ${status?.error ? 'text-red-400' : 'text-gray-400'}`} role="status">
            {label}{status?.error ? ` · ${status.error}` : ''}
            {status?.pending ? ' · Loading…' : !status?.error && !lastSuccess ? ' · Waiting for data' : ''}
            {lastSuccess && <> · Last success <time dateTime={lastSuccess.toISOString()}>{lastSuccess.toLocaleTimeString()}</time></>}
        </div>
    );
}
