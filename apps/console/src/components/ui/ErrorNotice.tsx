import type { ReactNode } from 'react';
import { AlertCircle } from 'lucide-react';

export const ErrorNotice = ({ children }: { children: ReactNode }) => (
    <div className="bg-red-500/10 text-red-400 text-xs p-2.5 rounded-lg flex items-start gap-2 border border-red-500/20">
        <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
        <span>{children}</span>
    </div>
);
