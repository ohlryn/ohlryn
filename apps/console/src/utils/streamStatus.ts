import type { StreamStatus } from '../types';

const asStringArray = (value: unknown): string[] => {
    if (!Array.isArray(value)) return [];
    return value.filter((item): item is string => typeof item === 'string');
};

export const normalizeStreamStatus = (status: Partial<StreamStatus>): StreamStatus => ({
    stream_type: typeof status.stream_type === 'string' ? status.stream_type : 'unknown',
    connection_state: status.connection_state ?? 'disconnected',
    ...(status.availability ? { availability: status.availability } : {}),
    active: asStringArray(status.active),
    pending: asStringArray(status.pending),
    failed: asStringArray(status.failed),
    registered: asStringArray(status.registered),
    expected: asStringArray(status.expected),
    missing_expected: asStringArray(status.missing_expected),
});

export const normalizeStreamStatuses = (statuses: unknown): StreamStatus[] => {
    if (!Array.isArray(statuses)) return [];
    return statuses.map((status) => normalizeStreamStatus(status as Partial<StreamStatus>));
};
