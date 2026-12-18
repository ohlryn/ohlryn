import type { ComponentProps } from 'react';
import clsx from 'clsx';

const tones = {
    amber: 'bg-amber-500/10 text-amber-400 border-amber-500/20',
    emerald: 'bg-emerald-500/10 text-emerald-400 border-emerald-500/20',
    green: 'bg-green-500/10 text-green-400 border-green-500/20',
    red: 'bg-red-500/10 text-red-400 border-red-500/20',
};

type BadgeProps = ComponentProps<'div'> & { tone: keyof typeof tones };

export const Badge = ({ tone, className, ...props }: BadgeProps) => (
    <div {...props} className={clsx('py-1 rounded-lg text-xs font-medium border', tones[tone], className)} />
);
