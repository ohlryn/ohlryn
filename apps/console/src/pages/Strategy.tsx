import { StrategyView } from './StrategyView';
import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { getStrategyInfo } from '../services/api';
import type { StrategyInfo } from '../types';
import hljs from 'highlight.js/lib/core';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import 'highlight.js/styles/github-dark.css';
import { getErrorMessage, isAbortError } from '../utils/errors';

hljs.registerLanguage('json', json);
hljs.registerLanguage('python', python);

export const Strategy = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);

    const [strategies, setStrategies] = useState<StrategyInfo[]>([]);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [activeTab, setActiveTab] = useState(0);
    const [activeSection, setActiveSection] = useState<'config' | 'source'>('config');

    const fetchData = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        setIsLoading(true);
        setError(null);
        try {
            const result = await getStrategyInfo(connection, signal);
            setStrategies(result);
            setActiveTab(0);
        } catch (err: unknown) {
            if (isAbortError(err)) return;
            setError(getErrorMessage(err, 'Failed to fetch strategy info'));
        } finally {
            setIsLoading(false);
        }
    }, [connection]);

    useEffect(() => {
        const controller = new AbortController();
        fetchData(controller.signal);
        return () => controller.abort();
    }, [fetchData]);

    return <StrategyView
        connection={connection}
        strategies={strategies}
        activeTab={activeTab}
        error={error}
        isLoading={isLoading}
        setActiveTab={setActiveTab}
        setActiveSection={setActiveSection}
        activeSection={activeSection}
    />;
};
