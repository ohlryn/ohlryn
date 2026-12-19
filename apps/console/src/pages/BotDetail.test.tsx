import { detailKey } from '../utils/botRoute';
import type { QueryStatus } from '../utils/queryStatus';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode, useEffect } from 'react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { BotDetail } from './BotDetail';
import type { BotDetail as BotDetailType, GridOrder, Position, RiskReferenceTrade, RiskStatus, TradeHistory } from '../types';
import type { BotConnection } from '../store/connectionStore';
import { commandKey, type CommandStates } from '../utils/commands';

type PollingCall = {
    callback: () => void | Promise<unknown>;
    intervalMs: number;
    enabled: boolean;
    immediate: boolean;
};

const pollingCalls = vi.hoisted((): PollingCall[] => []);
const openingWindow = vi.hoisted(() => ({ bars: 2 }));

const mockStore = vi.hoisted(() => ({
    fetchBots: vi.fn(),
    // Both resolve as the store's do: the screen's second wave waits on them.
    fetchGlobalData: vi.fn(() => Promise.resolve()),
    fetchGlobalTrades: vi.fn(),
    selectBot: vi.fn(() => Promise.resolve()),
    refreshBot: vi.fn(),
    fetchOlderCandles: vi.fn(),
    cancelInflight: vi.fn(),
    startBot: vi.fn(),
    stopBot: vi.fn(),
    closePosition: vi.fn(),
    cancelPairOrders: vi.fn(),
    cancelOrder: vi.fn(),
    cancelGridOrders: vi.fn(),
    closeAllPositions: vi.fn(),
    manualEntry: vi.fn(),
    manualAdd: vi.fn(),
    manualReduce: vi.fn(),
    setBotOrder: vi.fn(),
    getBalance: vi.fn(),
    getRiskStatus: vi.fn(),
    getRiskStatusByConfig: vi.fn(),
    getTrades: vi.fn(),
    getEntryBlocks: vi.fn(),
    getManualQuote: vi.fn(),
    blockEntries: vi.fn(),
    liftEntryBlock: vi.fn(),
}));

const connections = vi.hoisted(() => [
    { id: 'conn-1', name: 'Live Bot', url: 'http://localhost:8000' },
    { id: 'conn-2', name: 'Paper Bot', url: 'http://localhost:8001' },
]);

vi.mock('../store/connectionStore', () => {
    const state = { connections };
    return {
        useConnectionStore: (selector?: (value: typeof state) => unknown) =>
            selector ? selector(state) : state,
    };
});

vi.mock('../store/botPreferencesStore', () => ({
    useBotPreferencesStore: () => ({
        botOrder: {},
        setBotOrder: mockStore.setBotOrder,
    }),
}));

vi.mock('../store/botStore', () => ({
    useBotStore: () => botStoreState,
}));

vi.mock('../hooks/useExchangeStream', () => ({
    useExchangeStream: () => ({ price: null, kline: null }),
}));

vi.mock('../hooks/usePolling', () => ({
    usePolling: (
        callback: () => void | Promise<unknown>,
        intervalMs: number,
        enabled: boolean,
        immediate: boolean = false,
    ) => {
        pollingCalls.push({ callback, intervalMs, enabled, immediate });
        useEffect(() => { if (immediate && enabled) void callback(); }, [callback, enabled, immediate]);
    },
}));

vi.mock('../components/TradingChart', () => ({
    TradingChart: ({ trades = [], referenceTrades = [], onNearHistoryStart, historyLeadBars }: {
        trades?: TradeHistory[]; referenceTrades?: RiskReferenceTrade[]; onNearHistoryStart?: () => void; historyLeadBars?: number;
    }) => (
        <>
            <div data-testid="chart-trades" data-history-lead={historyLeadBars}>{trades.map(t => t.pair).join(',')}</div>
            <div data-testid="chart-reference-trades">{referenceTrades.map(t => t.pair).join(',')}</div>
            <button type="button" onClick={() => onNearHistoryStart?.()}>Scroll near history start</button>
        </>
    ),
}));

vi.mock('../components/SortableBotItem', () => ({
    SortableBotItem: ({ pair, onClick }: { pair: string; onClick: () => void }) => (
        <button type="button" onClick={onClick}>{pair}</button>
    ),
}));

vi.mock('../services/api', () => ({
    getBalance: (...args: unknown[]) => mockStore.getBalance(...args),
    getRiskStatus: (...args: unknown[]) => mockStore.getRiskStatus(...args),
    getRiskStatusByConfig: (...args: unknown[]) => mockStore.getRiskStatusByConfig(...args),
    getTrades: (...args: unknown[]) => mockStore.getTrades(...args),
    getEntryBlocks: (...args: unknown[]) => mockStore.getEntryBlocks(...args),
    getManualQuote: (...args: unknown[]) => mockStore.getManualQuote(...args),
    blockEntries: (...args: unknown[]) => mockStore.blockEntries(...args),
    liftEntryBlock: (...args: unknown[]) => mockStore.liftEntryBlock(...args),
    // Read on use, so a case can say how many bars the chart opens with. Most
    // cases open on the window they set up, which is then already complete
    // and nothing is laid in front of it unasked.
    get INITIAL_CANDLE_LIMIT() { return openingWindow.bars; },
}));

const makeTrade = (pair: string, id: number): TradeHistory => ({
    trade_id: id,
    pair,
    side: 'LONG',
    type: 'MARKET',
    entry_price: 100,
    exit_price: 110,
    amount: 1,
    entry_time: `2026-06-2${id}T00:00:00Z`,
    exit_time: `2026-06-2${id}T01:00:00Z`,
    pnl: 10,
    pnl_pct: 10,
    exit_reason: 'take_profit',
    is_open: false,
    leverage: 1,
    fees: 0.1,
    slippage: 0,
    orders: [],
    custom_data: {},
    strategy_id: 'btc_breakout',
});

const btcTrade = makeTrade('BTC/USDT:USDT', 1);
const ethTrade = makeTrade('ETH/USDT:USDT', 2);

// The label rides in `pair`: the chart stub below prints it, and nothing here filters by it.
const makeReferenceTrade = (label: string): RiskReferenceTrade => ({
    entry_date: '2026-06-20T00:00:00Z',
    exit_date: '2026-06-20T01:00:00Z',
    pair: label,
    side: 'LONG',
    entry_price: 100,
    exit_price: 110,
    pnl: 10,
    pnl_pct: 10,
    amount: 1,
    stake_amount: 100,
    leverage: 1,
    fees: 0,
    slippage: 0,
    duration: 3_600,
});

const makeRiskStatus = (strategyId: string): RiskStatus => ({
    availability: { reference: 'available' },
    strategy_id: strategyId,
    has_reference: true,
    reference_trade_count: 1,
    ref_data_end: null,
    ref_generated_at: null,
});

const deferred = <T,>() => {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>(resolver => {
        resolve = resolver;
    });
    return { promise, resolve };
};

const selectedBotDetail: BotDetailType = {
    status: {
        pair: 'BTC/USDT:USDT',
        timeframe: '15m',
        strategy_name: 'Breakout',
        config_name: 'btc_breakout',
        is_running: true,
        exchange: 'binance',
        last_updated: null,
        current_price: 100,
        price_precision: 2,
    },
    position: null,
    active_orders: [],
    grid_orders: [],
    chart_config: {},
};

const botStoreState = {
    bots: [
        {
            ...selectedBotDetail.status,
            connectionId: 'conn-1',
            connectionName: 'Live Bot',
        },
    ],
    selectedBotDetail: selectedBotDetail as BotDetailType | null,
    detailSelection: detailKey('conn-1', 'BTC/USDT:USDT', 'btc_breakout'),
    detailQuery: undefined as QueryStatus | undefined,
    selectedBotCandles: [
        { time: 1, open: 100, high: 110, low: 90, close: 105, volume: 10 },
    ],
    connectionStatuses: {},
    streamStatuses: {},
    accountData: new Map<BotConnection, { positions?: Position[]; gridOrders?: GridOrder[]; trades?: TradeHistory[]; queries?: Record<string, QueryStatus> }>(),
    fetchBots: mockStore.fetchBots,
    fetchGlobalData: mockStore.fetchGlobalData,
    fetchGlobalTrades: mockStore.fetchGlobalTrades,
    selectBot: mockStore.selectBot,
    refreshBot: mockStore.refreshBot,
    fetchOlderCandles: mockStore.fetchOlderCandles,
    cancelInflight: mockStore.cancelInflight,
    startBot: mockStore.startBot,
    stopBot: mockStore.stopBot,
    closePosition: mockStore.closePosition,
    cancelPairOrders: mockStore.cancelPairOrders,
    cancelOrder: mockStore.cancelOrder,
    cancelGridOrders: mockStore.cancelGridOrders,
    closeAllPositions: mockStore.closeAllPositions,
    manualEntry: mockStore.manualEntry,
    manualAdd: mockStore.manualAdd,
    manualReduce: mockStore.manualReduce,
    commands: {} as CommandStates,
};

function setPositions(positions: Position[]) {
    botStoreState.accountData.set(connections[0], { ...botStoreState.accountData.get(connections[0]), positions });
}

const ConfigSwitcher = () => {
    const navigate = useNavigate();
    return (
        <>
            <button type="button" onClick={() => navigate('/bot/conn-1/BTC%2FUSDT%3AUSDT?config=beta')}>
                Switch config
            </button>
            <button type="button" onClick={() => navigate('/bot/conn-1/BTC%2FUSDT%3AUSDT?config=btc_breakout')}>
                Switch back
            </button>
            <button type="button" onClick={() => navigate('/bot/conn-1/ETH%2FUSDT%3AUSDT?config=btc_breakout')}>
                Switch pair
            </button>
            <button type="button" onClick={() => navigate('/bot/conn-2/BTC%2FUSDT%3AUSDT?config=btc_breakout')}>
                Switch connection
            </button>
        </>
    );
};

function renderBotDetail(initialEntries = ['/bot/conn-1/BTC%2FUSDT%3AUSDT?config=btc_breakout'], strict = false) {
    const route = () => (
        <MemoryRouter initialEntries={initialEntries}>
            <ConfigSwitcher />
            <Routes>
                <Route path="/bot/:connectionId/:pair" element={<BotDetail />} />
            </Routes>
        </MemoryRouter>
    );
    const element = () => strict ? <StrictMode>{route()}</StrictMode> : route();
    const rendered = render(element());
    return { ...rendered, rerenderRoute: () => rendered.rerender(element()) };
}

describe('BotDetail trade history', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        pollingCalls.length = 0;
        openingWindow.bars = 2;
        botStoreState.selectedBotCandles = [{ time: 1, open: 100, high: 110, low: 90, close: 105, volume: 10 }];
        botStoreState.bots = [{ ...selectedBotDetail.status, connectionId: 'conn-1', connectionName: 'Live Bot' }];
        botStoreState.accountData.clear();
        botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'btc_breakout');
        botStoreState.accountData.set(connections[0], { positions: [], trades: [btcTrade, ethTrade] });
        botStoreState.selectedBotDetail = selectedBotDetail;
        botStoreState.detailQuery = undefined;
        botStoreState.commands = {};
        mockStore.getBalance.mockResolvedValue(null);
        mockStore.getRiskStatus.mockResolvedValue([]);
        mockStore.getEntryBlocks.mockResolvedValue([]);
        mockStore.getManualQuote.mockResolvedValue({ leverage: 3 });
        mockStore.getRiskStatusByConfig.mockResolvedValue({});
        mockStore.getTrades.mockResolvedValue([btcTrade]);
    });

    it('차트와 포지션 요청이 끝난 뒤에야 잔고·risk·진입 금지·레버리지 시세를 묻는다', async () => {
        const chart = deferred<void>();
        const positions = deferred<void>();
        mockStore.selectBot.mockReturnValueOnce(chart.promise);
        mockStore.fetchGlobalData.mockReturnValueOnce(positions.promise);
        const secondWave = [mockStore.getBalance, mockStore.getRiskStatus, mockStore.getEntryBlocks, mockStore.getManualQuote];

        renderBotDetail();
        await waitFor(() => {
            expect(mockStore.selectBot).toHaveBeenCalledTimes(1);
            expect(mockStore.fetchGlobalData).toHaveBeenCalledTimes(1);
        });
        await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
        for (const request of secondWave) expect(request).not.toHaveBeenCalled();

        // 차트만 끝나도 아직이다: 포지션·그리드 요청이 연결을 쥐고 있다.
        await act(async () => { chart.resolve(); await chart.promise; });
        for (const request of secondWave) expect(request).not.toHaveBeenCalled();

        await act(async () => { positions.resolve(); await positions.promise; });
        await waitFor(() => {
            for (const request of secondWave) expect(request).toHaveBeenCalled();
        });
    });

    it('전환 전 선택의 차트 요청이 늦게 끝나도 새 페어를 끝난 것으로 덮지 않는다', async () => {
        const firstChart = deferred<void>();
        const nextChart = deferred<void>();
        mockStore.selectBot.mockReturnValueOnce(firstChart.promise).mockReturnValueOnce(nextChart.promise);
        renderBotDetail();
        await waitFor(() => expect(mockStore.selectBot).toHaveBeenCalledTimes(1));

        await userEvent.click(screen.getByRole('button', { name: 'Switch pair' }));
        await waitFor(() => expect(mockStore.selectBot).toHaveBeenCalledTimes(2));
        await act(async () => { nextChart.resolve(); await nextChart.promise; });
        await waitFor(() => expect(mockStore.getManualQuote).toHaveBeenCalledWith(expect.anything(), 'ETH/USDT:USDT', expect.anything()));
        const quote = mockStore.getManualQuote.mock.calls.at(-1)![2] as AbortSignal;

        // 버려진 첫 선택이 이제야 끝난다. 그 끝이 새 페어의 시세 요청을 취소하면 안 된다.
        await act(async () => { firstChart.resolve(); await firstChart.promise; });
        expect(quote.aborted).toBe(false);
    });

    it('같은 봇에서 페어를 바꾸면 계좌 단위 조회는 켜 둔 채, 새 페어의 시세만 새 차트 뒤에 묻는다', async () => {
        renderBotDetail();
        await waitFor(() => expect(mockStore.getManualQuote).toHaveBeenCalledTimes(1));

        const nextChart = deferred<void>();
        mockStore.selectBot.mockReturnValueOnce(nextChart.promise);
        const from = pollingCalls.length;
        await userEvent.click(screen.getByRole('button', { name: 'Switch pair' }));
        await waitFor(() => expect(mockStore.selectBot).toHaveBeenLastCalledWith('conn-1', 'ETH/USDT:USDT', 'btc_breakout'));
        await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });

        // 새 페어의 차트를 기다리는 동안에도 잔고·진입 금지 polling은 켜진 채다.
        const accountPolls = pollingCalls.slice(from).filter(call => call.intervalMs === 10_000);
        expect(accountPolls.length).toBeGreaterThan(0);
        expect(accountPolls.every(call => call.enabled)).toBe(true);
        expect(mockStore.getManualQuote).toHaveBeenCalledTimes(1);

        await act(async () => { nextChart.resolve(); await nextChart.promise; });
        await waitFor(() => expect(mockStore.getManualQuote).toHaveBeenLastCalledWith(
            expect.anything(), 'ETH/USDT:USDT', expect.anything(),
        ));
    });

    it('StrictMode에서도 상세·계좌·차트 마커를 한 번씩 조회하고 전체 거래 이력은 History 탭에서만 조회한다', async () => {
        renderBotDetail(undefined, true);
        await waitFor(() => {
            expect(mockStore.selectBot).toHaveBeenCalledTimes(1);
            expect(mockStore.fetchGlobalData).toHaveBeenCalledTimes(1);
            expect(mockStore.getTrades).toHaveBeenCalledTimes(1);
        });
        expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT');
        expect(mockStore.fetchGlobalTrades).not.toHaveBeenCalled();

        await userEvent.click(screen.getByRole('button', { name: /Trade History/ }));
        await waitFor(() => expect(mockStore.fetchGlobalTrades).toHaveBeenCalledWith('conn-1', 100));
        expect(mockStore.getTrades).toHaveBeenCalledTimes(1);
    });

    it('상세가 없으면 사이드바 봇 목록은 그려지고 본문에만 로딩 표시를 띄운다', () => {
        botStoreState.selectedBotDetail = null;
        botStoreState.detailQuery = { pending: true };
        renderBotDetail();

        // Sidebar (bot list) and the page frame render even without a detail.
        expect(screen.getByRole('heading', { name: 'Bots' })).toBeInTheDocument();
        expect(screen.getByText('BTC/USDT:USDT')).toBeInTheDocument();
        expect(screen.queryByText('Bot not found')).not.toBeInTheDocument();

        // Only the body reports the wait.
        const loading = screen.getByTestId('bot-detail-loading');
        expect(loading).toHaveAttribute('aria-busy', 'true');
        expect(loading.getAttribute('role')).toBe('status');

        // No command controls for the (unresolved) selection render while waiting.
        expect(screen.queryByRole('button', { name: /^(Start|Stop|Starting…|Stopping…)$/ })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Cancel All' })).not.toBeInTheDocument();
    });

    it('상세보다 캔들이 먼저 오면 차트를 먼저 그리고, 헤더 자리에서 상세를 기다린다', () => {
        botStoreState.selectedBotDetail = null;
        botStoreState.detailQuery = { pending: true };
        renderBotDetail();

        expect(screen.getByTestId('chart-trades')).toBeInTheDocument();
        expect(screen.getByTestId('bot-detail-loading')).toHaveAttribute('aria-busy', 'true');
        expect(screen.queryByRole('button', { name: /^(Start|Stop|Starting…|Stopping…)$/ })).not.toBeInTheDocument();
    });

    it('캔들도 상세도 없으면 차트 없이 본문에만 로딩 표시를 띄운다', () => {
        botStoreState.selectedBotDetail = null;
        botStoreState.selectedBotCandles = [];
        botStoreState.detailQuery = { pending: true };
        renderBotDetail();

        expect(screen.queryByTestId('chart-trades')).not.toBeInTheDocument();
        expect(screen.getByTestId('bot-detail-loading')).toBeInTheDocument();
    });

    it('읽기에 실패해 상세가 없으면 본문에 오류를 보이고 사이드바는 남는다', () => {
        botStoreState.selectedBotDetail = null;
        botStoreState.detailQuery = { pending: false, error: 'Connection refused' };
        renderBotDetail();

        expect(screen.getByText(/Detail · Connection refused/)).toBeInTheDocument();
        expect(screen.getByRole('heading', { name: 'Bots' })).toBeInTheDocument();
        expect(screen.getByText('BTC/USDT:USDT')).toBeInTheDocument();
    });

    it('A→B 전환 중에는 사이드바 DOM이 유지되고 A의 명령 버튼이 사라졌다가 B의 상세가 오면 되돌아온다', async () => {
        const detailWithOrder: BotDetailType = {
            ...selectedBotDetail,
            active_orders: [{
                order_id: 'o1', client_order_id: 'c1', pair: 'BTC/USDT:USDT', side: 'BUY', type: 'LIMIT',
                price: 100, amount: 1, status: 'open', timestamp: '2026-06-20T00:00:00Z',
                position_effect: null, tag: null, fees: null, slippage: null,
            }],
        };
        botStoreState.selectedBotDetail = detailWithOrder;
        const view = renderBotDetail();
        const sidebarHeading = screen.getByRole('heading', { name: 'Bots' });
        expect(screen.getByRole('button', { name: /Stop/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Cancel All' })).toBeInTheDocument();

        // The route changes before the store clears or replaces A's detail.
        await userEvent.click(screen.getByRole('button', { name: 'Switch connection' }));

        // Same sidebar DOM node -- not unmounted/remounted.
        expect(screen.getByRole('heading', { name: 'Bots' })).toBe(sidebarHeading);
        expect(screen.getByTestId('bot-detail-loading')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Stop/ })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Cancel All' })).not.toBeInTheDocument();

        // B's detail arrives.
        botStoreState.detailSelection = detailKey('conn-2', 'BTC/USDT:USDT', 'btc_breakout');
        botStoreState.selectedBotDetail = detailWithOrder;
        view.rerenderRoute();

        expect(screen.queryByTestId('bot-detail-loading')).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Stop/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Cancel All' })).toBeInTheDocument();
    });

    it('shows only the routed account after switching to the same pair on another connection', async () => {
        const position: Position = {
            pair: 'BTC/USDT:USDT', strategy_id: 'btc_breakout', side: 'LONG', amount: 1,
            entry_price: 100, current_price: 101, unrealized_pnl: 1, unrealized_pnl_pct: 1,
            leverage: 1, entry_time: '', stop_loss: null, take_profit: null, take_profit_percent: null,
        };
        botStoreState.accountData.set(connections[0], {
            positions: [position],
            gridOrders: [{ pair: position.pair, side: 'LONG', level: 1, price: 100, amount: 1, order_id: 'grid-a', is_active: true }],
        });

        const view = renderBotDetail();
        expect(screen.getByRole('button', { name: /Open Positions\s+1/ })).toBeInTheDocument();
        await userEvent.click(screen.getByRole('button', { name: /Active Grid Orders/ }));
        expect(screen.getByText('grid-a')).toBeInTheDocument();

        await userEvent.click(screen.getByRole('button', { name: 'Switch connection' }));
        expect(screen.getByRole('button', { name: 'Open Positions' })).toBeInTheDocument();
        expect(screen.queryByText('grid-a')).not.toBeInTheDocument();

        // B's positions succeeded and its grid is still unavailable.
        botStoreState.detailSelection = detailKey('conn-2', 'BTC/USDT:USDT', 'btc_breakout');
        botStoreState.accountData.set(connections[1], {
            positions: [{ ...position, amount: 2 }, { ...position, strategy_id: 'second', amount: 3 }],
            queries: { gridOrders: { pending: false, error: 'Grid read failed' } },
        });
        view.rerenderRoute();
        expect(screen.getByRole('button', { name: /Open Positions\s+2/ })).toBeInTheDocument();
        expect(screen.queryByText('grid-a')).not.toBeInTheDocument();
        expect(screen.getByText(/Grid read failed/)).toBeInTheDocument();
        expect(screen.queryByText('No active grid orders')).not.toBeInTheDocument();
        expect(screen.queryByText(/Connection lost/)).not.toBeInTheDocument();
    });

    it('전환 중에는 해당 pair에 포지션이 있어도 수동 주문 패널이 진입 모드로 조작되지 않는다', () => {
        // selectedGlobalPosition is looked up by selectedBotDetail.status.pair, which
        // is unavailable while selectedBotDetail is null -- without this guard the
        // panel would draw "no position" (entry mode, LONG/SHORT both armed) even
        // though this pair holds a real position.
        setPositions([{
            pair: 'BTC/USDT:USDT', strategy_id: 'btc_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }]);
        botStoreState.selectedBotDetail = null;
        botStoreState.detailQuery = { pending: true };
        renderBotDetail();

        expect(screen.queryByRole('button', { name: 'LONG' })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'SHORT' })).not.toBeInTheDocument();
    });

    it('start 진행 중에는 Starting…으로 비활성이고, stop 실패 사유를 보인다', () => {
        botStoreState.selectedBotDetail = { ...selectedBotDetail, status: { ...selectedBotDetail.status, is_running: false } };
        botStoreState.commands = { [commandKey.start]: { status: 'pending' } };
        const view = renderBotDetail();
        expect(screen.getByRole('button', { name: /Starting…/ })).toBeDisabled();

        botStoreState.selectedBotDetail = selectedBotDetail;
        botStoreState.commands = { [commandKey.stop]: { status: 'failed', message: 'Engine busy' } };
        view.rerenderRoute();
        expect(screen.getByRole('alert')).toHaveTextContent('Engine busy');
        expect(screen.getByRole('button', { name: /Stop/ })).toBeEnabled();
    });

    it('포지션 close 진행과 수동 주문 실패를 해당 위치에 보인다', () => {
        setPositions([{
            pair: 'ETH/USDT:USDT', strategy_id: 'eth_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }]);
        botStoreState.commands = {
            [commandKey.closePosition('ETH/USDT:USDT', 'eth_breakout')]: { status: 'pending' },
            [commandKey.manual]: { status: 'failed', message: 'insufficient margin' },
        };
        renderBotDetail();

        expect(screen.getByRole('button', { name: 'Closing…' })).toBeDisabled();
        expect(screen.getByRole('alert')).toHaveTextContent('insufficient margin');
    });

    it('risk_status는 전 전략 분량을 받으므로 30초보다 자주 묻지 않는다', async () => {
        renderBotDetail();
        await waitFor(() => expect(mockStore.getRiskStatus).toHaveBeenCalled());
        await act(async () => {});

        const riskIntervals: number[] = [];
        for (const call of [...pollingCalls]) {
            mockStore.getRiskStatus.mockClear();
            await act(async () => { await call.callback(); });
            if (mockStore.getRiskStatus.mock.calls.length > 0) riskIntervals.push(call.intervalMs);
        }

        expect(riskIntervals.length).toBeGreaterThan(0);
        expect(Math.min(...riskIntervals)).toBeGreaterThanOrEqual(30_000);
    });

    it('직접 진입해 봇 목록이 비어 있어도 StrictMode에서 목록을 한 번만 요청한다', async () => {
        botStoreState.bots = [];
        renderBotDetail(undefined, true);
        await waitFor(() => expect(mockStore.fetchBots).toHaveBeenCalledTimes(1));
    });

    it('다른 페어의 포지션 변화는 현재 차트 마커를 다시 조회하지 않는다', async () => {
        const view = renderBotDetail();
        await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

        setPositions([{
            pair: 'ETH/USDT:USDT', strategy_id: 'eth_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }]);
        view.rerenderRoute();
        await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });

        expect(mockStore.getTrades).toHaveBeenCalledTimes(1);
    });

    it('같은 연결의 봇을 전환할 때 계좌 전체 데이터는 다시 요청하지 않는다', async () => {
        renderBotDetail();
        await waitFor(() => expect(mockStore.fetchGlobalData).toHaveBeenCalledTimes(1));

        await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));
        await waitFor(() => expect(mockStore.selectBot).toHaveBeenLastCalledWith('conn-1', 'BTC/USDT:USDT', 'beta'));
        expect(mockStore.fetchGlobalData).toHaveBeenCalledTimes(1);
    });

    it('history 탭은 전체 거래 이력을 보여주고 차트 마커는 선택 pair 거래만 유지한다', async () => {
        // Trade History 탭은 전역 거래 이력을 보여주되, 차트 마커는 현재 선택된 pair 거래만 사용해야 한다.
        renderBotDetail();

        await waitFor(() => {
            expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT');
        });
        expect(screen.getByTestId('chart-trades')).not.toHaveTextContent('ETH/USDT:USDT');
        expect(screen.getByRole('button', { name: /Trade History\s+2/ })).toBeInTheDocument();

        await userEvent.click(screen.getByRole('button', { name: /Trade History/ }));

        const historyTable = screen.getByRole('table');
        expect(within(historyTable).getByText('BTC/USDT:USDT')).toBeInTheDocument();
        expect(within(historyTable).getByText('ETH/USDT:USDT')).toBeInTheDocument();
    });

    it('history 탭 폴링은 표시 중인 전역 거래 이력을 다시 가져온다', async () => {
        // History 탭이 선택된 동안 주기 폴링은 테이블의 source인 전역 거래 이력도 갱신해야 한다.
        renderBotDetail();

        await userEvent.click(screen.getByRole('button', { name: /Trade History/ }));
        await waitFor(() => {
            expect(mockStore.fetchGlobalTrades).toHaveBeenCalledWith('conn-1', 100);
        });

        mockStore.fetchGlobalTrades.mockClear();
        const pollDetail = pollingCalls.filter(call => call.intervalMs === 5000).at(-1);
        expect(pollDetail).toBeDefined();

        await act(async () => {
            await pollDetail?.callback();
        });

        expect(mockStore.fetchGlobalTrades).toHaveBeenCalledWith('conn-1', 100);
    });

    it('다른 connection의 전역 거래 이력은 새 route에서 보여주지 않는다', async () => {
        // 전역 거래 이력은 connection 단위 데이터이므로 현재 route와 다른 connection의 stale 데이터를 숨겨야 한다.
        botStoreState.accountData.set(connections[0], { trades: [btcTrade] });

        renderBotDetail(['/bot/conn-2/ETH%2FUSDT%3AUSDT?config=eth_breakout']);

        await userEvent.click(screen.getByRole('button', { name: /Trade History/ }));

        expect(screen.queryByRole('table')).not.toBeInTheDocument();
        expect(screen.getByText('Trade history · Waiting for data')).toBeInTheDocument();
    });

    it('같은 pair에서 config를 바꾸면 이전 reference trade cache를 재사용하지 않는다', async () => {
        const alphaTrade = makeReferenceTrade('alpha');
        const betaTrade = makeReferenceTrade('beta');
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout'), makeRiskStatus('beta')]);
        mockStore.getRiskStatusByConfig.mockResolvedValueOnce({
            ...makeRiskStatus('btc_breakout'),
            vanilla_trades: [alphaTrade],
        });

        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));
        await waitFor(() => expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('alpha'));

        botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'beta');
        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            status: { ...selectedBotDetail.status, config_name: 'beta' },
        };
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout'), makeRiskStatus('beta')]);
        mockStore.getRiskStatusByConfig.mockResolvedValueOnce({
            ...makeRiskStatus('beta'),
            vanilla_trades: [betaTrade],
        });

        await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));

        await waitFor(() => expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('beta'));
        expect(mockStore.getRiskStatusByConfig).toHaveBeenLastCalledWith(
            expect.anything(),
            'beta',
            'BTC/USDT:USDT',
            'step1',
            undefined,
            1,
            2,
        );
    });

    it('이전 config의 늦은 reference 응답이 현재 config 결과를 지우지 않는다', async () => {
        const alphaRequest = deferred<RiskStatus>();
        const betaRequest = deferred<RiskStatus>();
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout'), makeRiskStatus('beta')]);
        mockStore.getRiskStatusByConfig
            .mockReturnValueOnce(alphaRequest.promise)
            .mockReturnValueOnce(betaRequest.promise);

        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));

        botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'beta');
        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            status: { ...selectedBotDetail.status, config_name: 'beta' },
        };
        await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));

        await act(async () => {
            betaRequest.resolve({ ...makeRiskStatus('beta'), vanilla_trades: [makeReferenceTrade('beta')] });
            await betaRequest.promise;
        });
        await waitFor(() => expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('beta'));

        await act(async () => {
            alphaRequest.resolve({ ...makeRiskStatus('btc_breakout'), vanilla_trades: [makeReferenceTrade('alpha')] });
            await alphaRequest.promise;
        });

        expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('beta');
    });

    it('reference 요청 중 Trades로 돌아가면 늦은 응답이 비교 모드를 다시 켜지 않는다', async () => {
        const referenceRequest = deferred<RiskStatus>();
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout')]);
        mockStore.getRiskStatusByConfig.mockReturnValueOnce(referenceRequest.promise);

        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));
        await userEvent.click(screen.getByRole('button', { name: 'Trades' }));

        await act(async () => {
            referenceRequest.resolve({
                ...makeRiskStatus('btc_breakout'),
                vanilla_trades: [makeReferenceTrade('late-original')],
            });
            await referenceRequest.promise;
        });

        expect(screen.getByRole('button', { name: 'Trades' })).toHaveClass('bg-gray-600');
        expect(screen.getByTestId('chart-reference-trades')).toBeEmptyDOMElement();
    });
    it('rejects mismatched reference trades even if the response contains them', async () => {
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout')]);
        mockStore.getRiskStatusByConfig.mockResolvedValue({ ...makeRiskStatus('btc_breakout'),
            availability: { runtime: 'available', reference: 'mismatch' },
            vanilla_trades: [makeReferenceTrade('wrong-venue')],
        });
        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));
        await waitFor(() => expect(mockStore.getRiskStatusByConfig).toHaveBeenCalled());
        expect(screen.getByTestId('chart-reference-trades')).toBeEmptyDOMElement();
    });

    it('clears an accepted overlay when a later status says stale', async () => {
        const ready = makeRiskStatus('btc_breakout');
        mockStore.getRiskStatus.mockResolvedValue([ready]);
        mockStore.getRiskStatusByConfig.mockResolvedValue({ ...ready, vanilla_trades: [makeReferenceTrade('old')] });
        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));
        await waitFor(() => expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('old'));
        mockStore.getRiskStatus.mockResolvedValue([{ ...ready, availability: { runtime: 'available', reference: 'stale' }, reference_reason: 'reference-data-stale' }]);
        const riskPoll = pollingCalls.filter(call => call.intervalMs === 30_000).at(-1);
        await act(async () => { await riskPoll?.callback(); });
        expect(screen.getByTestId('chart-reference-trades')).toBeEmptyDOMElement();
        expect(screen.queryByRole('button', { name: 'vs Original' })).not.toBeInTheDocument();
        expect(screen.getByText(/reference-data-stale/)).toBeInTheDocument();
    });

    describe('C6: 과거 봉·거래 스크롤', () => {
        const olderBar = (time: number) => ({ time, open: 1, high: 1, low: 1, close: 1, volume: 1 });

        beforeEach(() => {
            botStoreState.selectedBotCandles = [olderBar(1000), olderBar(1100)];
        });

        it('짧은 창으로 열리면 그 선택의 첫 묶음이 끝난 뒤 여는 창의 나머지를 거래와 함께 앞에 채운다', async () => {
            openingWindow.bars = 1000;
            const chart = deferred<void>();
            mockStore.selectBot.mockReturnValueOnce(chart.promise);
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));
            expect(mockStore.fetchOlderCandles).not.toHaveBeenCalled();

            await act(async () => { chart.resolve(); await chart.promise; });

            // 봉 간격 100초, 가장 오래된 봉 1000, 이미 2봉: 그 앞 998봉.
            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1));
            expect(mockStore.fetchOlderCandles.mock.calls[0].slice(3, 5)).toEqual([1000 - 100 * 998, 1000]);
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(2));
            expect(mockStore.getTrades.mock.calls[1].slice(5, 7)).toEqual([1000 - 100 * 998, 1000]);

            // 한 선택에 한 번이다.
            botStoreState.selectedBotCandles = [olderBar(900), ...botStoreState.selectedBotCandles];
            await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
            expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1);
        });

        it('레버리지 시세는 여는 창을 다 채운 뒤에 묻는다', async () => {
            openingWindow.bars = 1000;
            const fill = deferred<boolean>();
            mockStore.fetchOlderCandles.mockReturnValueOnce(fill.promise);
            renderBotDetail();
            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1));
            await waitFor(() => expect(mockStore.getEntryBlocks).toHaveBeenCalled());
            expect(mockStore.getManualQuote).not.toHaveBeenCalled();

            await act(async () => { fill.resolve(true); await fill.promise; });

            await waitFor(() => expect(mockStore.getManualQuote).toHaveBeenCalledTimes(1));
        });

        it('비취소 오류는 빈 응답으로 세지 않고, 다음 트리거에서 다시 시도한다(C6-R Minor)', async () => {
            mockStore.fetchOlderCandles.mockRejectedValueOnce(new Error('network error'));
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

            const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1));
            errorSpy.mockRestore();

            // A later trigger is not permanently blocked by that failure.
            mockStore.fetchOlderCandles.mockClear();
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));

            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalled());
        });

        it('취소된 요청 묶음은 이전 선택을 끝으로 기록하지 않는다(C6-R F-M3)', async () => {
            const pendingFirst = deferred<boolean>();
            mockStore.fetchOlderCandles.mockReturnValueOnce(pendingFirst.promise);
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

            // A's scroll starts and is still in flight when the user switches away.
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));

            // The abandoned request answers late, after the switch -- its
            // own finally-block must not write an "exhausted" verdict for A.
            pendingFirst.resolve(false);
            await act(async () => { await Promise.resolve(); await Promise.resolve(); });

            // Back to A: its scroll must still work, not be stuck exhausted.
            await userEvent.click(screen.getByRole('button', { name: 'Switch back' }));
            mockStore.fetchOlderCandles.mockClear();
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));

            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalled());
        });

        it('캔들 창이 아직 없으면 실거래를 요청하지 않는다(C6-R2 N-M1)', async () => {
            botStoreState.selectedBotCandles = [];
            renderBotDetail();
            await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });

            expect(mockStore.getTrades).not.toHaveBeenCalled();
        });

        it('첫 캔들이 도착하면 그 창으로 실거래를 요청한다(C6-R2 N-M1)', async () => {
            botStoreState.selectedBotCandles = [];
            const view = renderBotDetail();
            await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
            expect(mockStore.getTrades).not.toHaveBeenCalled();

            botStoreState.selectedBotCandles = [olderBar(1000), olderBar(1100)];
            view.rerenderRoute();

            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));
            expect(mockStore.getTrades).toHaveBeenCalledWith(
                expect.anything(), 'BTC/USDT:USDT', 2000, 'btc_breakout', expect.anything(), 1000, 1101,
            );
        });

        it('실거래 조회가 pair 전체가 아니라 화면에 실린 캔들 구간을 담는다(C6-R F-M2)', async () => {
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

            // [limit, config, signal, start, end] -- a generous but finite
            // cap (never 0/"unbounded", C6-R2 N-M1), and start/end match the
            // candle window already on screen (1000-1100), not a fixed
            // recent count.
            expect(mockStore.getTrades).toHaveBeenCalledWith(
                expect.anything(), 'BTC/USDT:USDT', 2000, 'btc_breakout', expect.anything(), 1000, 1101,
            );
        });

        it('과거 봉이 붙어 창이 넓어지면 이후 재조회도 그 넓어진 구간을 담는다(C6-R F-M2)', async () => {
            const view = renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

            // A scroll-back page widens the candle window (simulated directly,
            // the way the store's own prepend would).
            botStoreState.selectedBotCandles = [olderBar(800), ...botStoreState.selectedBotCandles];
            mockStore.getTrades.mockClear();
            // A position count change (for this pair) re-triggers fetchSelectedTrades.
            setPositions([{
                pair: 'BTC/USDT:USDT', strategy_id: 'btc_breakout', side: 'LONG',
                amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
                unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
                stop_loss: null, take_profit: null, take_profit_percent: null,
            }]);
            view.rerenderRoute();

            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalled());
            const [, , , , , start] = mockStore.getTrades.mock.calls.at(-1)!;
            expect(start).toBe(800);
        });

        it('왼쪽 끝 근처 범위 이벤트가 겹쳐 와도 봉·실거래 요청 묶음은 한 번만 나간다', async () => {
            const pendingOlder = deferred<boolean>();
            mockStore.fetchOlderCandles.mockReturnValue(pendingOlder.promise);
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));
            mockStore.getTrades.mockClear();

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));

            expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1);
            expect(mockStore.getTrades).toHaveBeenCalledTimes(1);

            pendingOlder.resolve(true);
            await act(async () => { await pendingOlder.promise; });
        });

        it('한 번의 트리거로 바로 앞 2500봉 한 페이지를 받고, 차트에는 한 페이지를 앞서 들고 있게 한다', async () => {
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));
            expect(screen.getByTestId('chart-trades')).toHaveAttribute('data-history-lead', '2500');

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(1));
            await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });

            // 봉 간격 100초, 가장 오래된 봉 1000. 다음 페이지는 차트가 다시 부를 때 받는다.
            const calls = mockStore.fetchOlderCandles.mock.calls;
            expect(calls).toHaveLength(1);
            expect(calls[0].slice(3, 5)).toEqual([1000 - 100 * 2500, 1000]);
        });

        it('연속 두 번 빈 응답이면 끝으로 보고 다음 트리거에서 더 묻지 않는다', async () => {
            mockStore.fetchOlderCandles.mockResolvedValue(false);
            renderBotDetail();
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(1));

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await waitFor(() => expect(mockStore.fetchOlderCandles).toHaveBeenCalledTimes(2));

            mockStore.fetchOlderCandles.mockClear();
            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await act(async () => { await Promise.resolve(); });
            expect(mockStore.fetchOlderCandles).not.toHaveBeenCalled();
        });

        it('과거 실거래 응답이 이미 가진 거래와 id로 겹치면 중복 없이 앞에 붙인다', async () => {
            const newOlderTrade = { ...btcTrade, trade_id: 42 };
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            mockStore.getTrades
                .mockResolvedValueOnce([btcTrade]) // initial load
                .mockResolvedValueOnce([btcTrade, newOlderTrade]); // scroll-triggered older fetch, overlapping
            renderBotDetail();
            await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT'));

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            await waitFor(() => expect(mockStore.getTrades).toHaveBeenCalledTimes(2));

            const shown = screen.getByTestId('chart-trades').textContent?.split(',') ?? [];
            expect(shown.filter(p => p === 'BTC/USDT:USDT')).toHaveLength(2);
        });

        it('전환 전에 보낸 과거 거래 요청이 늦게 와도 새 선택 화면에는 붙지 않는다', async () => {
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            const pendingOlderTrades = deferred<TradeHistory[]>();
            mockStore.getTrades
                .mockResolvedValueOnce([btcTrade]) // initial load for the first selection
                .mockReturnValueOnce(pendingOlderTrades.promise); // the scroll-triggered older fetch
            renderBotDetail();
            await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT'));

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));

            mockStore.getTrades.mockResolvedValue([ethTrade]); // the new selection's own initial load
            botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'beta');
            await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));
            await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('ETH/USDT:USDT'));

            pendingOlderTrades.resolve([{ ...btcTrade, trade_id: 999 }]);
            await act(async () => { await pendingOlderTrades.promise; });

            expect(screen.getByTestId('chart-trades')).toHaveTextContent('ETH/USDT:USDT');
            expect(screen.getByTestId('chart-trades')).not.toHaveTextContent('BTC/USDT:USDT');
        });

        it('선택을 전환하면 진행 중인 과거 요청 묶음의 신호를 취소한다', async () => {
            mockStore.fetchOlderCandles.mockResolvedValue(true);
            const pendingOlderTrades = deferred<TradeHistory[]>();
            let capturedSignal: AbortSignal | undefined;
            mockStore.getTrades
                .mockResolvedValueOnce([btcTrade]) // initial load for the first selection
                .mockImplementationOnce((...args: unknown[]) => {
                    capturedSignal = args[4] as AbortSignal;
                    return pendingOlderTrades.promise;
                });
            renderBotDetail();
            await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT'));

            await userEvent.click(screen.getByRole('button', { name: 'Scroll near history start' }));
            expect(capturedSignal?.aborted).toBe(false);

            mockStore.getTrades.mockResolvedValue([ethTrade]);
            botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'beta');
            await userEvent.click(screen.getByRole('button', { name: 'Switch config' }));
            await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('ETH/USDT:USDT'));

            expect(capturedSignal?.aborted).toBe(true);
            pendingOlderTrades.resolve([]);
            await act(async () => { await pendingOlderTrades.promise; });
        });
    });
});

describe('BotDetail operator controls', () => {
    const activeBlock = {
        block_id: 7, scope: 'instrument' as const, target: 'BTC/USDT:USDT', starts_at: '2026-10-14T00:00:00Z', ends_at: null,
        cancel_pending: true, include_operator: false, reason: 'CPI', created_at: '2026-10-14T00:00:00Z', requested_by: 'console',
        lifted_at: null, lift_reason: null, cancelled_at: null, status: 'active' as const,
    };

    beforeEach(() => {
        vi.clearAllMocks();
        pollingCalls.length = 0;
        openingWindow.bars = 2;
        botStoreState.selectedBotCandles = [{ time: 1, open: 100, high: 110, low: 90, close: 105, volume: 10 }];
        botStoreState.bots = [{ ...selectedBotDetail.status, connectionId: 'conn-1', connectionName: 'Live Bot' }];
        botStoreState.accountData.clear();
        botStoreState.detailSelection = detailKey('conn-1', 'BTC/USDT:USDT', 'btc_breakout');
        setPositions([]);
        botStoreState.selectedBotDetail = selectedBotDetail;
        botStoreState.commands = {};
        mockStore.getBalance.mockResolvedValue(null);
        mockStore.getRiskStatus.mockResolvedValue([]);
        mockStore.getEntryBlocks.mockResolvedValue([]);
        mockStore.getManualQuote.mockResolvedValue({ leverage: 3 });
        mockStore.getTrades.mockResolvedValue([btcTrade]);
        mockStore.blockEntries.mockResolvedValue({});
        mockStore.liftEntryBlock.mockResolvedValue({});
    });

    it('상세가 레버리지 바인딩을 실어 오면 거래소 시세를 묻지 않고 그 값을 보인다', async () => {
        botStoreState.selectedBotDetail = { ...selectedBotDetail, leverage_binding: { leverage: 5, fixed_by: 'strategy' } };
        renderBotDetail();

        await waitFor(() => expect(screen.getByTitle(/cannot choose another/)).toHaveTextContent('5x'));
        await waitFor(() => expect(mockStore.getEntryBlocks).toHaveBeenCalled());
        await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
        expect(mockStore.getManualQuote).not.toHaveBeenCalled();
    });

    it('레버리지 바인딩을 모르는 이전 서버에는 시세를 물어 레버리지를 보인다', async () => {
        renderBotDetail();

        await waitFor(() => expect(screen.getByTitle(/cannot choose another/)).toHaveTextContent('3x'));
        expect(mockStore.getManualQuote).toHaveBeenCalledTimes(1);
    });

    it('전략의 마지막 신호와 처리 결과를 보이고 반대 방향 운영자 진입은 확인에서 경고한다', async () => {
        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            signal: { state: 'known', closed_at: '2026-10-14T00:00:00Z', decision: 'long', result: 'held', reason: 'paused', plan: null, next_decision_at: null },
        };
        renderBotDetail();

        expect(screen.getByLabelText('Last signal')).toHaveTextContent('LONG');
        expect(screen.getByLabelText('Last signal')).toHaveTextContent('held: the bot is paused');
        await waitFor(() => expect(screen.getByTitle(/cannot choose another/)).toHaveTextContent('3x'));
        await userEvent.click(screen.getByRole('button', { name: 'SHORT' }));
        expect(screen.getByRole('dialog', { name: 'Confirm' })).toHaveTextContent('opposite of the last signal');
        expect(mockStore.manualEntry).not.toHaveBeenCalled();
    });

    it('이 종목에 걸린 진입 금지를 배너로 보이고 바로 해제할 수 있다', async () => {
        mockStore.getEntryBlocks.mockResolvedValue([activeBlock]);
        renderBotDetail();

        const banner = await screen.findByText(/New entries blocked \(symbol\)/);
        expect(banner).toHaveTextContent('CPI');
        expect(screen.getByText(/Your order here is still allowed/)).toBeInTheDocument();
        await userEvent.click(within(banner).getByRole('button', { name: 'Lift now' }));
        expect(mockStore.liftEntryBlock).toHaveBeenCalledWith(expect.objectContaining({ id: 'conn-1' }), 7);
    });

    it('진입 금지 창에서 범위와 기간을 정해 보내고 Entry Blocks 탭으로 옮긴다', async () => {
        renderBotDetail();
        await userEvent.click(screen.getByRole('button', { name: /Block entries/ }));
        const dialog = screen.getByRole('dialog', { name: 'Block new entries' });
        await userEvent.click(within(dialog).getByRole('radio', { name: /This symbol/ }));
        await userEvent.click(within(dialog).getByRole('button', { name: '12h' }));
        await userEvent.type(within(dialog).getByPlaceholderText('e.g. US CPI release'), 'FOMC');
        await userEvent.click(within(dialog).getByRole('button', { name: 'Block entries' }));

        expect(mockStore.blockEntries).toHaveBeenCalledWith(expect.anything(), {
            scope: 'instrument', target: 'BTC/USDT:USDT', duration_seconds: 43_200,
            cancel_pending: true, include_operator: false, reason: 'FOMC',
        });
        await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Block new entries' })).toBeNull());
        expect(screen.getByRole('button', { name: /Entry Blocks/ })).toHaveClass('text-white');
    });

    it('Signal only는 운영자 거래를 차트에서 빼고 운영자 기여 손익을 따로 보인다', async () => {
        const operatorTrade = { ...makeTrade('OPERATOR', 3), entry_origin: 'operator' as const, pnl: -4 };
        mockStore.getTrades.mockResolvedValue([btcTrade, operatorTrade]);
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout')]);
        renderBotDetail();

        await waitFor(() => expect(screen.getByTestId('chart-trades')).toHaveTextContent('BTC/USDT:USDT,OPERATOR'));
        expect(screen.getByText(/1 operator trade \(not in the backtest\) · closed PnL -4.00/)).toBeInTheDocument();
        await userEvent.click(screen.getByRole('button', { name: 'Signal only' }));
        expect(screen.getByTestId('chart-trades')).toHaveTextContent(/^BTC\/USDT:USDT$/);
        expect(screen.getByText('operator trades hidden')).toBeInTheDocument();
    });

    it('같은 종목의 수동 포지션 칩은 Manual 화면의 그 종목으로 간다', async () => {
        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            manual_position: { instrument_id: 'BTC/USDT:USDT', side: 'short', amount: 0.5, average_price: 99 } as BotDetailType['manual_position'],
        };
        render(
            <MemoryRouter initialEntries={['/bot/conn-1/BTC%2FUSDT%3AUSDT?config=btc_breakout']}>
                <Routes>
                    <Route path="/bot/:connectionId/:pair" element={<BotDetail />} />
                    <Route path="/manual/:connectionId" element={<ManualProbe />} />
                </Routes>
            </MemoryRouter>,
        );
        await userEvent.click(screen.getByRole('button', { name: /Manual S 0.5 on this symbol/ }));
        expect(screen.getByTestId('manual-probe')).toHaveTextContent('/manual/conn-1?sym=BTC%2FUSDT%3AUSDT');
    });
});

const ManualProbe = () => {
    const location = useLocation();
    return <div data-testid="manual-probe">{location.pathname + location.search}</div>;
};
