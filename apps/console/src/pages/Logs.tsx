import { LogsView } from './LogsView';
import { useState, useEffect, useRef, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { usePolling } from '../hooks/usePolling';
import { getLogs } from '../services/api';
import type { LogResponse } from '../types';
import { getErrorMessage, isAbortError } from '../utils/errors';


type LogLevel = 'ALL' | 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR';

const POLL_INTERVAL = 3000;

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

    const follow = () => {
        setAutoScroll(true);
        isUserScrolling.current = false;
        scrollToBottom();
    };

    return <LogsView
        connection={connection}
        fileName={fileName}
        fetchInitial={fetchInitial}
        isLoading={isLoading}
        error={error}
        setLevel={setLevel}
        level={level}
        lines={lines}
        autoScroll={autoScroll}
        follow={follow}
        containerRef={containerRef}
        handleScroll={handleScroll}
    />;
};
