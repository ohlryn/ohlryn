import type { BotConnection } from '../store/connectionStore';

import { ScrollText, RefreshCw, ArrowDown } from 'lucide-react';

type LogLevel = 'ALL' | 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR';

const LEVEL_COLORS: Record<string, string> = {
    ERROR: 'text-red-400',
    CRITICAL: 'text-red-500',
    WARNING: 'text-yellow-400',
    INFO: 'text-green-400',
    DEBUG: 'text-gray-500',
};

function getLineColor(line: string): string {
    const match = line.match(/\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]/);
    if (match) return LEVEL_COLORS[match[1]] || 'text-gray-300';
    return 'text-gray-400';
}

export interface LogsViewProps {
    connection: BotConnection | undefined;
    fileName: string;
    fetchInitial: () => void;
    isLoading: boolean;
    error: string | null;
    setLevel: React.Dispatch<React.SetStateAction<LogLevel>>;
    level: LogLevel;
    lines: string[];
    autoScroll: boolean;
    containerRef: React.RefObject<HTMLDivElement | null>;
    handleScroll: () => void;
    follow: () => void;
}

export const LogsView = ({
    connection,
    fileName,
    fetchInitial,
    isLoading,
    error,
    setLevel,
    level,
    lines,
    autoScroll,
    containerRef,
    handleScroll,
    follow,
}: LogsViewProps) => {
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
                                onClick={follow}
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
