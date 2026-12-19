import { botDetailRoute } from '../utils/botRoute';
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

export const sampleConnection = connection;
export const sampleBot = dashboardExamples.normal.bots[0];
export const sampleBalance = dashboardExamples.normal.accountSummaries.sample.account_balance;
export const sampleTime = '2026-01-02T12:00:00Z';
export const sampleTimestamp = Date.parse(sampleTime);
export const sampleVenue = { unit: 'USDT', cashAccount: false };
export const sampleError = 'Sample server unavailable';

const id = sampleConnection.id;
export const previewScreens = [
    { id: 'dashboard', label: 'Dashboard', path: '/' },
    { id: 'connection', label: 'Connection', path: `/bots/${id}` },
    { id: 'bot', label: 'Bot detail', path: botDetailRoute(sampleBot) },
    { id: 'performance', label: 'Performance', path: `/performance/${id}` },
    { id: 'capital', label: 'Capital', path: `/capital/${id}` },
    { id: 'strategy', label: 'Strategy', path: `/strategy/${id}` },
    { id: 'universe', label: 'Universe', path: `/universe/${id}` },
    { id: 'logs', label: 'Logs', path: `/logs/${id}` },
    { id: 'manual', label: 'Manual', path: `/manual/${id}` },
] as const;
