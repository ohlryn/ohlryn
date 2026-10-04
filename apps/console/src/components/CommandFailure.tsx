import clsx from 'clsx';

/** Why a command did not go through, next to the button that sent it. */
export const CommandFailure = ({ message, className }: { message: string | null; className?: string }) =>
    message ? (
        <span role="alert" title={message} className={clsx('block text-[11px] leading-tight text-red-400 break-words', className)}>
            Failed: {message}
        </span>
    ) : null;
