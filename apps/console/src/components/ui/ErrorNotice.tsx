import type { ReactNode } from 'react';
import { AlertCircle } from 'lucide-react';
import clsx from 'clsx';

interface ErrorNoticeProps {
    children: ReactNode;
    variant?: 'form' | 'banner';
    className?: string;
}

export const ErrorNotice = ({ children, variant = 'form', className }: ErrorNoticeProps) => (
    <div className={clsx(
        'bg-red-500/10 text-red-400 rounded-lg border',
        variant === 'form'
            ? 'text-xs p-2.5 flex items-start gap-2 border-red-500/20'
            : 'border-red-500/30 p-4 text-sm animate-fade-in',
        className,
    )}>
        {variant === 'form' ? (
            <>
                <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                <span>{children}</span>
            </>
        ) : children}
    </div>
);
