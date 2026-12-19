import type { ComponentProps } from 'react';
import clsx from 'clsx';

type TextInputProps = ComponentProps<'input'> & { elevated?: boolean };

export const TextInput = ({ elevated = false, className, ...props }: TextInputProps) => (
    <input
        {...props}
        className={clsx(
            'w-full border border-border-subtle rounded-lg px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500/50 focus:ring-1 focus:ring-blue-500/20 transition-all',
            elevated ? 'bg-surface-elevated' : 'bg-surface',
            className,
        )}
    />
);
