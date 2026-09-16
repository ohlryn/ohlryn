import { useState, useEffect, useRef, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { usePolling } from '../hooks/usePolling';
import { getLogs } from '../services/api';
import type { LogResponse } from '../types';
import { getErrorMessage, isAbortError } from '../utils/errors';

import { ScrollText, RefreshCw, ArrowDown } from 'lucide-react';

type LogLevel = 'ALL' | 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR';

const LEVEL_COLORS: Record<string, string> = {
    ERROR: 'text-red-400',
    CRITICAL: 'text-red-500',
    WARNING: 'text-yellow-400',
    INFO: 'text-green-400',
    DEBUG: 'text-gray-500',
};

const POLL_INTERVAL = 3000;

function getLineColor(line: string): string {
    const match = line.match(/\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]/);
    if (match) return LEVEL_COLORS[match[1]] || 'text-gray-300';
    return 'text-gray-400';
}

export const Logs = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const { connections } = useConnectionStore();
    const connection = connections.find(c => c.id === connectionId);

    const [lines, setLines] = useState<string[]>([]);
    const cursor = useRef(0);
    const source = useRef<string | null>(null);
    const generation = useRef(0);
    const [ready, setReady] = useState(false);
    const [fileName, setFileName] = useState('');
    const [level, setLevel] = useState<LogLevel>('ALL');
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [autoScroll, setAutoScroll] = useState(true);

    const containerRef = useRef<HTMLDivElement>(null);
    const isUserScrolling = useRef(false);
    const autoScrollRef = useRef(autoScroll);
    useEffect(() => { autoScrollRef.current = autoScroll; }, [autoScroll]);

    // Detect manual scroll to pause auto-scroll
    const handleScroll = useCallback(() => {
        const el = containerRef.current;
        if (!el) return;
        const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 50;
        if (atBottom) {
            isUserScrolling.current = false;
            setAutoScroll(true);
        } else {
            isUserScrolling.current = true;
            setAutoScroll(false);
        }
    }, []);

    const scrollToBottom = useCallback(() => {
        const el = containerRef.current;
        if (el) {
            el.scrollTop = el.scrollHeight;
        }
    }, []);

    const sourceKey = (result: LogResponse) => `${result.cursor_kind ?? 'byte_offset'}:${result.file_name}`;

    const fetchInitial = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        const current = ++generation.current;
        setReady(false);
        setIsLoading(true);
        setError(null);
        try {
            const result = await getLogs(connection, 500, 0, level === 'ALL' ? undefined : level, signal);
            if (signal?.aborted || current !== generation.current) return;
            setLines(result.lines);
            cursor.current = result.cursor;
            source.current = sourceKey(result);
            setFileName(result.file_name);
            setTimeout(scrollToBottom, 50);
        } catch (err: unknown) {
            if (isAbortError(err) || current !== generation.current) return;
            setError(getErrorMessage(err, 'Failed to fetch logs'));
        } finally {
            if (!signal?.aborted && current === generation.current) {
                setIsLoading(false);
                setReady(true);
            }
        }
    }, [connection, level, scrollToBottom]);

    const fetchIncremental = useCallback(async (signal?: AbortSignal) => {
        if (!connection) return;
        const current = generation.current;
        try {
            const levelParam = level === 'ALL' ? undefined : level;
            let result = await getLogs(connection, 500, cursor.current, levelParam, signal);
            if (signal?.aborted || current !== generation.current) return;
            const reset = source.current !== sourceKey(result) || result.cursor < cursor.current;
            if (reset) {
                result = await getLogs(connection, 500, 0, levelParam, signal);
                if (signal?.aborted || current !== generation.current) return;
            }
            setLines(prev => (reset ? result.lines : [...prev, ...result.lines]).slice(-5000));
            cursor.current = result.cursor;
            source.current = sourceKey(result);
            setFileName(result.file_name);
            setError(null);
            if (autoScrollRef.current && result.lines.length) setTimeout(scrollToBottom, 50);
        } catch (err: unknown) {
            if (!isAbortError(err) && current === generation.current) {
                setError(getErrorMessage(err, 'Failed to fetch logs'));
            }
        }
    }, [connection, level, scrollToBottom]);

    const cancelRequests = useCallback(() => { ++generation.current; }, []);

    useEffect(() => {
        const controller = new AbortController();
        cursor.current = 0;
        source.current = null;
        setLines([]);
        void fetchInitial(controller.signal);
        return () => { controller.abort(); cancelRequests(); };
    }, [fetchInitial, cancelRequests]);

    usePolling(fetchIncremental, POLL_INTERVAL, ready);

    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }

    const levels: LogLevel[] = ['ALL', 'DEBUG', 'INFO', 'WARNING', 'ERROR'];

    return (
        <div className="min-h-screen bg-surface-base text-white">
            <div className="max-w-7xl mx-auto p-6 space-y-4">
                {/* Header */}
                <div className="flex items-center justify-between">
                    <div>
                        <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
                            <ScrollText className="w-6 h-6 text-blue-400" />
                            Logs
                        </h1>
                        <p className="text-sm text-gray-500 mt-0.5">
                            {connection.name} &middot; {fileName || 'No log file'}
                        </p>
                    </div>
                    <button
                        onClick={() => fetchInitial()}
                        disabled={isLoading}
                        className="p-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg transition-all hover:border-border-hover"
                    >
                        <RefreshCw className={`w-5 h-5 text-gray-400 ${isLoading ? 'animate-spin' : ''}`} />
                    </button>
                </div>

                {error && (
                    <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 text-red-400 text-sm">
                        {error}
                    </div>
                )}

                {/* Controls */}
                <div className="flex items-center justify-between">
                    <div className="flex gap-1">
                        {levels.map(l => (
                            <button
                                key={l}
                                onClick={() => setLevel(l)}
                                className={`px-3 py-1 text-xs rounded-md transition-all ${
                                    level === l
                                        ? 'bg-blue-500/20 text-blue-400 border border-blue-500/30'
                                        : 'text-gray-500 hover:text-gray-300 border border-transparent hover:bg-surface-elevated'
                                }`}
                            >
                                {l}
                            </button>
                        ))}
                    </div>
                    <div className="flex items-center gap-2 text-xs text-gray-500">
                        <span>{lines.length} lines</span>
                        {!autoScroll && (
                            <button
                                onClick={() => {
                                    setAutoScroll(true);
                                    isUserScrolling.current = false;
                                    scrollToBottom();
                                }}
                                className="flex items-center gap-1 px-2 py-1 bg-blue-500/20 text-blue-400 rounded-md hover:bg-blue-500/30 transition-all"
                            >
                                <ArrowDown className="w-3 h-3" />
                                Follow
                            </button>
                        )}
                    </div>
                </div>

                {/* Log Content */}
                <div
                    ref={containerRef}
                    onScroll={handleScroll}
                    className="bg-[#0d1117] border border-border-subtle rounded-xl overflow-auto font-mono text-xs leading-5 p-4 shadow-card"
                    style={{ height: 'calc(100vh - 280px)', minHeight: '400px' }}
                >
                    {isLoading && lines.length === 0 ? (
                        <div className="text-gray-600 text-center py-10">Loading logs...</div>
                    ) : lines.length === 0 ? (
                        <div className="text-gray-600 text-center py-10">No log data available</div>
                    ) : (
                        lines.map((line, i) => (
                            <div key={i} className={`${getLineColor(line)} hover:bg-white/5 px-1`}>
                                {line}
                            </div>
                        ))
                    )}
                </div>
            </div>
        </div>
    );
};
