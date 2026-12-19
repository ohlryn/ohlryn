import type { ReactNode } from 'react';
import type { NavigateFunction } from 'react-router-dom';
import { ArrowLeft } from 'lucide-react';

export const UniversePageView = ({ connection, navigate, children }: {
    connection: { name: string } | undefined;
    navigate: NavigateFunction;
    children: ReactNode;
}) => {
    if (!connection) {
        return <div className="p-8 text-white">Connection not found</div>;
    }


    return (
        <div className="p-8 max-w-7xl mx-auto">
            <button
                onClick={() => navigate('/')}
                className="flex items-center gap-2 text-gray-500 hover:text-white mb-6 transition-colors px-3 py-1.5 -ml-3 rounded-lg hover:bg-surface-elevated"
            >
                <ArrowLeft className="w-4 h-4" />
                <span className="text-sm">Back to Dashboard</span>
            </button>

            <div className="mb-6">
                <h1 className="text-2xl font-bold text-white tracking-tight">{connection.name}</h1>
                <p className="text-gray-500 text-sm mt-1">Cross-Sectional Universe</p>
            </div>

            {children}
        </div>
    );
};
