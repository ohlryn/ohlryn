import { act, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode } from 'react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { BotDetail } from './BotDetail';
import type { BotDetail as BotDetailType, Position, RiskReferenceTrade, RiskStatus, TradeHistory } from '../types';
import { commandKey, type CommandStates } from '../utils/commands';

type PollingCall = {
    callback: () => void | Promise<unknown>;
    intervalMs: number;
    enabled: boolean;
    immediate: boolean;
};

const pollingCalls = vi.hoisted((): PollingCall[] => []);

const mockStore = vi.hoisted(() => ({
    fetchBots: vi.fn(),
    fetchGlobalData: vi.fn(),
    fetchGlobalTrades: vi.fn(),
    selectBot: vi.fn(),
    refreshBot: vi.fn(),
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
    clearError: vi.fn(),
    setBotOrder: vi.fn(),
    getBalance: vi.fn(),
    getRiskStatus: vi.fn(),
    getRiskStatusByConfig: vi.fn(),
    getTrades: vi.fn(),
}));

vi.mock('../store/connectionStore', () => {
    const state = {
        connections: [
            { id: 'conn-1', name: 'Live Bot', url: 'http://localhost:8000' },
            { id: 'conn-2', name: 'Paper Bot', url: 'http://localhost:8001' },
        ],
    };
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
        if (immediate && enabled) void callback();
    },
}));

vi.mock('../components/TradingChart', () => ({
    TradingChart: ({ trades = [], referenceTrades = [] }: { trades?: TradeHistory[]; referenceTrades?: RiskReferenceTrade[] }) => (
        <>
            <div data-testid="chart-trades">{trades.map(t => t.pair).join(',')}</div>
            <div data-testid="chart-reference-trades">{referenceTrades.map(t => t.flags.join(':')).join(',')}</div>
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

const makeReferenceTrade = (flag: string): RiskReferenceTrade => ({
    entry_date: '2026-06-20T00:00:00Z',
    exit_date: '2026-06-20T01:00:00Z',
    pair: 'BTC/USDT:USDT',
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
    flags: [flag],
});

const makeRiskStatus = (strategyId: string): RiskStatus => ({
    availability: { runtime: 'available', reference: 'available' },
    strategy_id: strategyId,
    enabled: true,
    state: 'normal',
    scale: 1,
    drawdown_pct: 0,
    equity: 1_000,
    peak: 1_000,
    has_reference: true,
    has_simulated: false,
    reference_trade_count: 1,
    missed_trade_count: 0,
    missed_trades: [],
    defensive_trade_count: 0,
    ref_data_end: null,
    ref_generated_at: null,
    defensive_trigger_pct: null,
    cb_trigger_pct: null,
    cb_resume_pct: null,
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
    selectedBotCandles: [
        { time: 1, open: 100, high: 110, low: 90, close: 105, volume: 10 },
    ],
    connectionStatuses: {},
    streamStatuses: {},
    globalPositions: [] as Position[],
    globalTrades: [btcTrade, ethTrade],
    globalTradesConnectionId: 'conn-1' as string | null,
    globalGridOrders: [],
    fetchBots: mockStore.fetchBots,
    fetchGlobalData: mockStore.fetchGlobalData,
    fetchGlobalTrades: mockStore.fetchGlobalTrades,
    selectBot: mockStore.selectBot,
    refreshBot: mockStore.refreshBot,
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
    error: null as string | null,
    clearError: mockStore.clearError,
    isLoading: false,
    commands: {} as CommandStates,
};

const ConfigSwitcher = () => {
    const navigate = useNavigate();
    return (
        <button type="button" onClick={() => navigate('/bot/conn-1/BTC%2FUSDT%3AUSDT?config=beta')}>
            Switch config
        </button>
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
        botStoreState.bots = [{ ...selectedBotDetail.status, connectionId: 'conn-1', connectionName: 'Live Bot' }];
        botStoreState.globalPositions = [];
        botStoreState.globalTrades = [btcTrade, ethTrade];
        botStoreState.globalTradesConnectionId = 'conn-1';
        botStoreState.selectedBotDetail = selectedBotDetail;
        botStoreState.error = null;
        botStoreState.isLoading = false;
        botStoreState.commands = {};
        mockStore.getBalance.mockResolvedValue(null);
        mockStore.getRiskStatus.mockResolvedValue([]);
        mockStore.getRiskStatusByConfig.mockResolvedValue({});
        mockStore.getTrades.mockResolvedValue([btcTrade]);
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
        botStoreState.isLoading = true;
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

    it('읽기에 실패해 상세가 없으면 본문에 오류를 보이고 사이드바는 남는다', () => {
        botStoreState.selectedBotDetail = null;
        botStoreState.isLoading = false;
        botStoreState.error = 'Connection refused';
        renderBotDetail();

        expect(screen.getByText('Connection refused')).toBeInTheDocument();
        expect(screen.getByRole('heading', { name: 'Bots' })).toBeInTheDocument();
        expect(screen.getByText('BTC/USDT:USDT')).toBeInTheDocument();
    });

    it('A→B 전환 중에는 사이드바 DOM이 유지되고 A의 명령 버튼이 사라졌다가 B의 상세가 오면 되돌아온다', () => {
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

        // A different selection: the store clears selectedBotDetail (botStore.ts selectBot).
        botStoreState.selectedBotDetail = null;
        botStoreState.isLoading = true;
        view.rerenderRoute();

        // Same sidebar DOM node -- not unmounted/remounted.
        expect(screen.getByRole('heading', { name: 'Bots' })).toBe(sidebarHeading);
        expect(screen.getByTestId('bot-detail-loading')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Stop/ })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Cancel All' })).not.toBeInTheDocument();

        // B's detail arrives.
        botStoreState.selectedBotDetail = detailWithOrder;
        botStoreState.isLoading = false;
        view.rerenderRoute();

        expect(screen.queryByTestId('bot-detail-loading')).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Stop/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Cancel All' })).toBeInTheDocument();
    });

    it('전환 중에는 해당 pair에 포지션이 있어도 수동 주문 패널이 진입 모드로 조작되지 않는다', () => {
        // selectedGlobalPosition is looked up by selectedBotDetail.status.pair, which
        // is unavailable while selectedBotDetail is null -- without this guard the
        // panel would draw "no position" (entry mode, LONG/SHORT both armed) even
        // though this pair holds a real position.
        botStoreState.globalPositions = [{
            pair: 'BTC/USDT:USDT', strategy_id: 'btc_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }];
        botStoreState.selectedBotDetail = null;
        botStoreState.isLoading = true;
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
        botStoreState.globalPositions = [{
            pair: 'ETH/USDT:USDT', strategy_id: 'eth_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }];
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

        botStoreState.globalPositions = [{
            pair: 'ETH/USDT:USDT', strategy_id: 'eth_breakout', side: 'LONG',
            amount: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1,
            unrealized_pnl_pct: 1, leverage: 1, entry_time: '2026-06-20T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        }];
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
        botStoreState.globalTrades = [btcTrade];
        botStoreState.globalTradesConnectionId = 'conn-1';

        renderBotDetail(['/bot/conn-2/ETH%2FUSDT%3AUSDT?config=eth_breakout']);

        await userEvent.click(screen.getByRole('button', { name: /Trade History/ }));

        const historyTable = screen.getByRole('table');
        expect(within(historyTable).queryByText('BTC/USDT:USDT')).not.toBeInTheDocument();
        expect(within(historyTable).getByText('No trades found')).toBeInTheDocument();
    });

    it('같은 pair에서 config를 바꾸면 이전 reference trade cache를 재사용하지 않는다', async () => {
        const alphaTrade = makeReferenceTrade('alpha');
        const betaTrade = makeReferenceTrade('beta');
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout')]);
        mockStore.getRiskStatusByConfig.mockResolvedValueOnce({
            ...makeRiskStatus('btc_breakout'),
            vanilla_trades: [alphaTrade],
        });

        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));
        await waitFor(() => expect(screen.getByTestId('chart-reference-trades')).toHaveTextContent('alpha'));

        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            status: { ...selectedBotDetail.status, config_name: 'beta' },
        };
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('beta')]);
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
        );
    });

    it('이전 config의 늦은 reference 응답이 현재 config 결과를 지우지 않는다', async () => {
        const alphaRequest = deferred<RiskStatus>();
        const betaRequest = deferred<RiskStatus>();
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('btc_breakout')]);
        mockStore.getRiskStatusByConfig
            .mockReturnValueOnce(alphaRequest.promise)
            .mockReturnValueOnce(betaRequest.promise);

        renderBotDetail();
        await userEvent.click(await screen.findByRole('button', { name: 'vs Original' }));

        botStoreState.selectedBotDetail = {
            ...selectedBotDetail,
            status: { ...selectedBotDetail.status, config_name: 'beta' },
        };
        mockStore.getRiskStatus.mockResolvedValue([makeRiskStatus('beta')]);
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

});
