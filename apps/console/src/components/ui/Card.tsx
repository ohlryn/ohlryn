import type { ComponentProps } from 'react';
import clsx from 'clsx';

const variants = {
    default: 'border-border-subtle rounded-xl shadow-card',
    error: 'border-red-500/30 rounded-xl shadow-card',
    empty: 'border-border-subtle rounded-2xl shadow-card',
    dialog: 'border-border-subtle rounded-2xl shadow-card-hover',
};

type CardProps = ComponentProps<'div'> & { variant?: keyof typeof variants };

export const Card = ({ variant = 'default', className, ...props }: CardProps) => (
    <div {...props} className={clsx('bg-surface border', variants[variant], className)} />
);
