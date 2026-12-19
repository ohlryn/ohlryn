import { PerformanceView } from './PerformanceView';
import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { getPerformance, getRiskStatus, getCostReconcileStatus } from '../services/api';
import type { PerformanceData, RiskStatus, CostReconcileStatus } from '../types';
import { getErrorMessage, isAbortError } from '../utils/errors';
import { useVenue } from '../hooks/useVenue';

export const Performance = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);
    const venue = useVenue(connectionId);

    const [data, setData] = useState<PerformanceData | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [riskStatuses, setRiskStatuses] = useState<RiskStatus[]>([]);
    const [selectedPairs, setSelectedPairs] = useState<string[]>([]);
    const [selectedStrategies, setSelectedStrategies] = useState<string[]>([]);
    const [showReconciliation, setShowReconciliation] = useState(false);
    const [reconcileStatus, setReconcileStatus] = useState<CostReconcileStatus | null>(null);

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        setIsLoading(true);
        setError(null);
        try {
            const filters = {
                ...(selectedPairs.length > 0 ? { pairs: selectedPairs } : {}),
                ...(selectedStrategies.length > 0 ? { strategyIds: selectedStrategies } : {}),
            };
            const result = await getPerformance(connection, filters, signal);
            setData(result);
        } catch (err: unknown) {
            if (isAbortError(err)) return;
            setError(getErrorMessage(err, 'Failed to fetch performance data'));
        } finally {
            setIsLoading(false);
        }
    }, [connection, selectedPairs, selectedStrategies]);

    useEffect(() => {
        const controller = new AbortController();
        fetchData(controller.signal);
        return () => controller.abort();
    }, [fetchData]);

    const fetchReconcileStatus = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        try {
            const result = await getCostReconcileStatus(connection, signal);
            setReconcileStatus(result);
        } catch (err: unknown) {
            if (!isAbortError(err)) console.error(err);
        }
    }, [connection]);

    useEffect(() => {
        // Reset on every open (and on a connection switch while it's open) --
        // caching across connections would show one account's job health
        // mislabeled as another's after switching in the connection dropdown.
        setReconcileStatus(null);
        if (!showReconciliation) return;
        const controller = new AbortController();
        fetchReconcileStatus(controller.signal);
        return () => controller.abort();
    }, [showReconciliation, connection, fetchReconcileStatus]);

    useEffect(() => {
        if (!connection) return;
        const controller = new AbortController();
        let timeout: ReturnType<typeof setTimeout>;
        setRiskStatuses([]);
        const refresh = async () => {
            try {
                const statuses = await getRiskStatus(connection, controller.signal);
                if (!controller.signal.aborted) setRiskStatuses(statuses);
            } catch {
                if (!controller.signal.aborted) {
                    setRiskStatuses(previous => previous.map(status => ({
                        ...status, has_reference: false,
                        availability: { reference: 'unavailable' },
                        reference_reason: 'reference-status-fetch-failed',
                    })));
                }
            } finally {
                if (!controller.signal.aborted) timeout = setTimeout(refresh, 30000);
            }
        };
        void refresh();
        return () => { controller.abort(); clearTimeout(timeout); };
    }, [connection]);

    return <PerformanceView
        connection={connection}
        venue={venue}
        data={data}
        isLoading={isLoading}
        error={error}
        riskStatuses={riskStatuses}
        selectedPairs={selectedPairs}
        setSelectedPairs={setSelectedPairs}
        selectedStrategies={selectedStrategies}
        setSelectedStrategies={setSelectedStrategies}
        showReconciliation={showReconciliation}
        setShowReconciliation={setShowReconciliation}
        reconcileStatus={reconcileStatus}
        fetchData={fetchData}
        fetchReconcileStatus={fetchReconcileStatus}
    />;
};
