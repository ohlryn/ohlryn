import { useState, useEffect, useCallback, useMemo } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { getStrategyInfo } from '../services/api';
import type { StrategyInfo } from '../types';
import { Code, FileJson, FileCode } from 'lucide-react';
import hljs from 'highlight.js/lib/core';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import 'highlight.js/styles/github-dark.css';
import { getErrorMessage, isAbortError } from '../utils/errors';

hljs.registerLanguage('json', json);
hljs.registerLanguage('python', python);

function basename(path: string): string {
    return path.split('/').pop() || path;
}

const HighlightedCode = ({ code, language }: { code: string; language: 'json' | 'python' }) => {
    const html = useMemo(
        () => hljs.highlight(code, { language }).value,
        [code, language],
    );

    return (
        <pre
            className="bg-[#0d1117] border border-border-subtle rounded-lg p-4 overflow-auto text-xs leading-5 font-mono"
            style={{ maxHeight: 'calc(100vh - 360px)', minHeight: '300px' }}
        >
            <code
                className={`hljs language-${language}`}
                dangerouslySetInnerHTML={{ __html: html }}
            />
        </pre>
    );
};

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

    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }

    const current = strategies[activeTab];

    return (
        <div className="min-h-screen bg-surface-base text-white">
            <div className="max-w-7xl mx-auto p-6 space-y-4">
                {/* Header */}
                <div>
                    <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
                        <Code className="w-6 h-6 text-blue-400" />
                        Strategy
                    </h1>
                    <p className="text-sm text-gray-500 mt-0.5">
                        {connection.name} &middot; {strategies.length} {strategies.length === 1 ? 'config' : 'configs'} loaded
                    </p>
                </div>

                {error && (
                    <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 text-red-400 text-sm">
                        {error}
                    </div>
                )}

                {isLoading ? (
                    <div className="text-gray-600 text-center py-20">Loading strategy info...</div>
                ) : strategies.length === 0 ? (
                    <div className="text-gray-600 text-center py-20">No strategies loaded</div>
                ) : (
                    <div className="bg-surface border border-border-subtle rounded-xl overflow-hidden shadow-card">
                        {/* Config file tabs */}
                        {strategies.length > 1 && (
                            <div className="flex border-b border-border-subtle bg-surface-elevated overflow-x-auto">
                                {strategies.map((s, i) => (
                                    <button
                                        key={i}
                                        onClick={() => setActiveTab(i)}
                                        className={`px-4 py-2.5 text-sm whitespace-nowrap border-b-2 transition-all ${
                                            activeTab === i
                                                ? 'border-blue-500 text-blue-400 font-medium bg-blue-500/5'
                                                : 'border-transparent text-gray-500 hover:text-gray-300 hover:bg-surface-overlay'
                                        }`}
                                    >
                                        {basename(s.config_path)}
                                    </button>
                                ))}
                            </div>
                        )}

                        {/* Strategy info header */}
                        {current && (
                            <>
                                <div className="px-5 py-3 border-b border-border-subtle flex items-center justify-between">
                                    <div>
                                        <h2 className="text-base font-semibold text-white">{current.strategy_name}</h2>
                                        <p className="text-xs text-gray-500 mt-0.5">{current.config_path}</p>
                                    </div>
                                </div>

                                {/* Config / Source toggle */}
                                <div className="flex border-b border-border-subtle">
                                    <button
                                        onClick={() => setActiveSection('config')}
                                        className={`flex items-center gap-2 px-5 py-2.5 text-sm transition-all border-b-2 ${
                                            activeSection === 'config'
                                                ? 'border-yellow-500 text-yellow-400 font-medium'
                                                : 'border-transparent text-gray-500 hover:text-gray-300'
                                        }`}
                                    >
                                        <FileJson className="w-3.5 h-3.5" />
                                        Config (JSON)
                                    </button>
                                    <button
                                        onClick={() => setActiveSection('source')}
                                        className={`flex items-center gap-2 px-5 py-2.5 text-sm transition-all border-b-2 ${
                                            activeSection === 'source'
                                                ? 'border-blue-500 text-blue-400 font-medium'
                                                : 'border-transparent text-gray-500 hover:text-gray-300'
                                        }`}
                                    >
                                        <FileCode className="w-3.5 h-3.5" />
                                        Strategy Code
                                        <span className="text-xs text-gray-600">{basename(current.strategy_file)}</span>
                                    </button>
                                </div>

                                {/* Content area */}
                                <div className="p-5">
                                    {activeSection === 'config' ? (
                                        <HighlightedCode
                                            code={JSON.stringify(current.config_content, null, 2)}
                                            language="json"
                                        />
                                    ) : (
                                        <HighlightedCode
                                            code={current.strategy_source || 'Source code not available'}
                                            language="python"
                                        />
                                    )}
                                </div>
                            </>
                        )}
                    </div>
                )}
            </div>
        </div>
    );
};
