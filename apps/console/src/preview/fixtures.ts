import type { DashboardViewProps } from '../pages/DashboardView';

export const scenarios = ['normal', 'empty', 'loading', 'error'] as const;
export type Scenario = (typeof scenarios)[number];

type DashboardData = Pick<DashboardViewProps,
    'sortedConnections' | 'bots' | 'connectionStatuses' | 'streamStatuses' | 'accountSummaries' | 'isLoading'>;

const connection = { id: 'sample', name: 'Sample', url: 'https://sample.example.invalid' };
export const mockConnection = { id: 'added', name: 'Demo', url: 'https://added.example.invalid' };

const empty: DashboardData = {
    sortedConnections: [],
    bots: [],
    connectionStatuses: {},
    streamStatuses: {},
    accountSummaries: {},
    isLoading: false,
};

export const dashboardExamples: Record<Scenario, DashboardData> = {
    normal: {
        ...empty,
        sortedConnections: [connection],
        bots: [{
            connectionId: connection.id,
            connectionName: connection.name,
            pair: 'SAMPLE/USDT',
            timeframe: '15m',
            strategy_name: 'Example Strategy',
            config_name: 'Example Run',
            is_running: true,
            exchange: '',
            order_mode: 'paper',
            last_updated: null,
            current_price: 125,
            price_precision: 2,
        }],
        connectionStatuses: { sample: { status: 'connected', uptimeSeconds: 4200 } },
        accountSummaries: {
            sample: {
                account_balance: {
                    currency: 'USDT',
                    total_equity: 2512.5,
                    wallet_balance: 2500,
                    free: 2000,
                    used: 500,
                    unrealized_pnl: 12.5,
                },
                open_position_count: 1,
            },
        },
    },
    empty,
    loading: { ...empty, sortedConnections: [connection], isLoading: true },
    error: {
        ...empty,
        sortedConnections: [connection],
        connectionStatuses: { sample: { status: 'error', error: 'Sample server unavailable' } },
    },
};

export const scenarioLabels: Record<Scenario, string> = {
    normal: 'Normal',
    empty: 'Empty',
    loading: 'Loading',
    error: 'Error',
};
