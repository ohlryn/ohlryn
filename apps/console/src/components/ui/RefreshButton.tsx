import { RefreshCw } from 'lucide-react';

interface RefreshButtonProps {
    loading: boolean;
    onClick: () => void;
}

export const RefreshButton = ({ loading, onClick }: RefreshButtonProps) => (
    <button
        onClick={onClick}
        className="p-2 bg-surface-elevated hover:bg-surface-overlay border border-border-subtle rounded-lg transition-all hover:border-border-hover"
    >
        <RefreshCw className={`w-5 h-5 text-gray-400 ${loading ? 'animate-spin' : ''}`} />
    </button>
);
