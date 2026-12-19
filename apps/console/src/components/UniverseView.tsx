import { UniverseContent } from './UniverseContent';
import { useState, useEffect, useCallback, useRef } from 'react';
import { AxiosError } from 'axios';
import { getUniverse, resumePortfolio, type UniverseResponse } from '../services/api';
import { getErrorMessage } from '../utils/errors';
import type { BotConnection } from '../store/connectionStore';
import { usePolling } from '../hooks/usePolling';

interface UniverseViewProps {
    connection: BotConnection;
    isBotRunning?: boolean | null;
}

export const UniverseView = ({ connection, isBotRunning = true }: UniverseViewProps) => {
    const [selectedStrategy, setSelectedStrategy] = useState<string | undefined>(undefined);
    const [data, setData] = useState<UniverseResponse | null>(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    // Keyed by strategy: switching strategies does not carry another's refusal along.
    const [resume, setResume] = useState<{ strategy: string; sending: boolean; failure: string | null } | null>(null);


    const fetchData = useCallback(async (signal?: AbortSignal) => {
        try {
            const result = await getUniverse(connection, signal, selectedStrategy);
            if (signal?.aborted) return;
            setData(result);
            if (result.strategy_id && selectedStrategy !== result.strategy_id) setSelectedStrategy(result.strategy_id);
            setError(null);
        } catch (err: unknown) {
            if (signal?.aborted) return;
            if (err instanceof AxiosError && err.response?.status === 404) {
                setError('No cross-sectional engine');
            } else {
                setError(err instanceof AxiosError ? err.message : 'Failed to fetch');
            }
        } finally {
            if (!signal?.aborted) setLoading(false);
        }
    }, [connection, selectedStrategy]);

    // Each poll replaces the one before it, so a strategy switch drops the
    // answer for the strategy it left. Unmounting drops whatever is in flight.
    const pollAbortRef = useRef<AbortController | null>(null);
    const poll = useCallback(async () => {
        pollAbortRef.current?.abort();
        const controller = new AbortController();
        pollAbortRef.current = controller;
        await fetchData(controller.signal);
    }, [fetchData]);
    usePolling(poll, 30000, true, true);
    useEffect(() => () => { pollAbortRef.current?.abort(); }, []);

    const resumeRebalance = useCallback(async (strategy: string) => {
        setResume({ strategy, sending: true, failure: null });
        try {
            await resumePortfolio(connection, strategy);
            setResume(null);
        } catch (err) {
            setResume({ strategy, sending: false, failure: getErrorMessage(err, 'Resume failed.') });
        } finally {
            await poll();
        }
    }, [connection, poll]);

    return <UniverseContent
        loading={loading}
        error={error}
        data={data}
        setLoading={setLoading}
        setSelectedStrategy={setSelectedStrategy}
        isBotRunning={isBotRunning}
        resume={resume}
        resumeRebalance={resumeRebalance}
    />;
};
