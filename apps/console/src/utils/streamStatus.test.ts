import { describe, expect, it } from 'vitest';
import { normalizeStreamStatus, normalizeStreamStatuses } from './streamStatus';

describe('normalizeStreamStatus', () => {
    it('fills missing stream arrays for older payloads', () => {
        const status = normalizeStreamStatus({
            stream_type: 'futures',
            connection_state: 'connected',
            active: ['btcusdt@markPrice@1s'],
            registered: ['btcusdt@markPrice@1s'],
        });

        expect(status).toEqual({
            stream_type: 'futures',
            connection_state: 'connected',
            active: ['btcusdt@markPrice@1s'],
            pending: [],
            failed: [],
            registered: ['btcusdt@markPrice@1s'],
            expected: [],
            missing_expected: [],
        });
    });

    it('returns an empty list for invalid status collections', () => {
        expect(normalizeStreamStatuses(undefined)).toEqual([]);
        expect(normalizeStreamStatuses({})).toEqual([]);
    });
});


it('preserves unavailable native stream evidence instead of treating missing subscriptions as empty', () => {
    const status = normalizeStreamStatus({ stream_type: 'funding', connection_state: 'unknown', availability: 'unknown' });
    expect(status.connection_state).toBe('unknown');
    expect(status.availability).toBe('unknown');
});
