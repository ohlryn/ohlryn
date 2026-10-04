/** What an operator command on the screen is doing, keyed by what it acts on. */
export type CommandState =
    | { status: 'pending' }
    | { status: 'failed'; message: string };

export type CommandStates = Readonly<Record<string, CommandState>>;

/**
 * One key per thing a button acts on, so one row's "Closing…" is not another's.
 * A pair can be held by several strategies, hence the strategy in the key.
 */
export const commandKey = {
    start: 'start',
    stop: 'stop',
    closeAll: 'close-all',
    cancelAllOrders: 'cancel-all-orders',
    cancelGridOrders: 'cancel-grid-orders',
    manual: 'manual',
    closePosition: (pair: string, strategyId?: string) => `close:${pair}:${strategyId ?? ''}`,
    cancelPairOrders: (pair: string, strategyId?: string) => `cancel-pair-orders:${pair}:${strategyId ?? ''}`,
    cancelOrder: (pair: string, orderId: string) => `cancel-order:${pair}:${orderId}`,
} as const;

export const isPending = (commands: CommandStates | undefined, key: string): boolean =>
    commands?.[key]?.status === 'pending';

export const failureOf = (commands: CommandStates | undefined, key: string): string | null => {
    const state = commands?.[key];
    return state?.status === 'failed' ? state.message : null;
};
