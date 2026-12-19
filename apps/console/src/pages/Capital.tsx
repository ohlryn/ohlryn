import { CapitalView } from './CapitalView';
import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import {
    getCapital,
    addManualCashFlowWindow,
    editManualCashFlowWindow,
    deleteManualCashFlowWindow,
} from '../services/api';
import type { CapitalPageData } from '../types';
import { getErrorMessage, isAbortError } from '../utils/errors';
import { useVenue } from '../hooks/useVenue';

export const Capital = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);
    const venue = useVenue(connectionId);

    const [data, setData] = useState<CapitalPageData | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        setIsLoading(true);
        setError(null);
        try {
            const result = await getCapital(connection, signal);
            setData(result);
        } catch (err: unknown) {
            if (isAbortError(err)) return;
            setError(getErrorMessage(err, 'Failed to fetch capital data'));
        } finally {
            setIsLoading(false);
        }
    }, [connection]);

    useEffect(() => {
        const controller = new AbortController();
        fetchData(controller.signal);
        return () => controller.abort();
    }, [fetchData]);

    const saveWindow = async (id: number | null, window: Parameters<typeof addManualCashFlowWindow>[1]) => {
        if (!connection) return;
        if (id != null) {
            await editManualCashFlowWindow(connection, id, window);
        } else {
            await addManualCashFlowWindow(connection, window);
        }
    };

    const deleteWindow = async (id: number) => {
        if (connection) await deleteManualCashFlowWindow(connection, id);
    };

    return <CapitalView
        connection={connection}
        unit={venue.unit}
        data={data}
        isLoading={isLoading}
        error={error}
        setError={setError}
        refresh={fetchData}
        saveWindow={saveWindow}
        deleteWindow={deleteWindow}
    />;
};
