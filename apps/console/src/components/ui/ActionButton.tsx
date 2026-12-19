import type { ComponentProps } from 'react';
import clsx from 'clsx';

const variants = {
    primary: 'bg-blue-600 hover:bg-blue-500 text-white shadow-glow-sm hover:shadow-glow',
    quiet: 'text-gray-500 hover:text-white hover:bg-surface-overlay',
};

type ActionButtonProps = ComponentProps<'button'> & {
    variant: keyof typeof variants;
};

export const ActionButton = ({ variant, className, ...props }: ActionButtonProps) => (
    <button {...props} className={clsx('transition-all', variants[variant], className)} />
);
