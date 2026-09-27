import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { Performance } from './Performance';
import type { PerformanceData, RiskStatus, CostReconcileStatus } from '../types';

const chartMocks = vi.hoisted(() => ({
    setData: vi.fn(),
    addSeries: vi.fn(() => ({
        setData: chartMocks.setData,
        createPriceLine: vi.fn(),
    })),
}));

// lightweight-charts는 DOM canvas API를 필요로 하므로 v5 public API를 mock 처리
vi.mock('lightweight-charts', () => ({
    LineSeries: 'LineSeries',
    AreaSeries: 'AreaSeries',
    createChart: vi.fn(() => ({
        addSeries: chartMocks.addSeries,
        timeScale: vi.fn(() => ({
            fitContent: vi.fn(),
            getVisibleLogicalRange: vi.fn(),
            setVisibleLogicalRange: vi.fn(),
            subscribeVisibleLogicalRangeChange: vi.fn(),
            unsubscribeVisibleLogicalRangeChange: vi.fn(),
        })),
        subscribeCrosshairMove: vi.fn(),
        unsubscribeCrosshairMove: vi.fn(),
        setCrosshairPosition: vi.fn(),
        clearCrosshairPosition: vi.fn(),
        applyOptions: vi.fn(),
        remove: vi.fn(),
    })),
    ColorType: { Solid: 'Solid' },
    CrosshairMode: { Normal: 0 },
}));

// store mock
vi.mock('../store/connectionStore', () => {
    const connections = [{ id: 'conn-1', name: 'Test Bot', url: 'http://localhost:8000' }];
    return { useConnectionStore: () => ({ connections }) };
});

// api mock
const mockGetPerformance = vi.fn<(...args: unknown[]) => Promise<PerformanceData>>();
const mockGetRiskStatus = vi.fn<(...args: unknown[]) => Promise<RiskStatus[]>>(() => Promise.resolve([]));
const mockGetCostReconcileStatus = vi.fn<(...args: unknown[]) => Promise<CostReconcileStatus>>(() => Promise.resolve({
    last_success: null, failure_count: 0, last_error: null, orphan_funding_events: 0,
    pending_reconciles: 0, unavailable_reconciles: 0, unmatched_events: 0,
}));
vi.mock('../services/api', () => ({
    getPerformance: (...args: unknown[]) => mockGetPerformance(...args),
    getRiskStatus: (...args: unknown[]) => mockGetRiskStatus(...args),
    getCostReconcileStatus: (...args: unknown[]) => mockGetCostReconcileStatus(...args),
}));

const makeRiskStatus = (overrides: Partial<RiskStatus>): RiskStatus => ({
    strategy_id: 'test_strategy',
    enabled: true,
    state: 'normal',
    scale: 1.0,
    drawdown_pct: 0,
    equity: 0,
    peak: 0,
    has_reference: true,
    has_simulated: false,
    reference_trade_count: 0,
    missed_trade_count: 0,
    defensive_trade_count: 0,
    missed_trades: [],
    ref_data_end: null,
    ref_generated_at: null,
    defensive_trigger_pct: null,
    cb_trigger_pct: null,
    cb_resume_pct: null,
    ...overrides,
});

const basePerformanceData: PerformanceData = {
    total_pnl: 1000,
    total_unrealized_pnl: 0,
    total_fees: 50,
    total_funding_fee: -12,
    total_costs: 38,
    net_pnl: 962,
    initial_capital: 10000,
    current_capital: 11000,
    roi_pct: 10,
    account_balance: {
        total_equity: 11000,
        wallet_balance: 11000,
        free: 5000,
        used: 6000,
        unrealized_pnl: 0,
    },
    trade_count: 10,
    win_count: 6,
    loss_count: 4,
    win_rate: 60,
    avg_return_pct: 1.5,
    profit_factor: 1.8,
    best_trade_pnl: 300,
    worst_trade_pnl: -100,
    max_consecutive_losses: 2,
    avg_duration_minutes: 120,
    first_trade_time: '2024-01-01T00:00:00Z',
    last_trade_time: '2024-01-31T00:00:00Z',
    per_pair: [],
    daily_returns: [],
    weekly_returns: [],
    monthly_returns: [],
    yearly_returns: [],
    cumulative_pnl: [],
    cumulative_pnl_gross: [],
};

function renderPerformance() {
    return render(
        <MemoryRouter initialEntries={['/performance/conn-1']}>
            <Routes>
                <Route path="/performance/:connectionId" element={<Performance />} />
            </Routes>
        </MemoryRouter>
    );
}

describe('Performance — realized performance filters', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockGetRiskStatus.mockResolvedValue([]);
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            available_pairs: ['BTC/USDT', 'PAXG/USDT:USDT'],
            available_strategies: ['breakout', 'pullback'],
            scope: { pairs: [], strategy_ids: [] },
        } as PerformanceData);
    });

    it('pair와 strategy를 복수 선택하고 Clear filters로 전체 해제한다', async () => {
        const user = userEvent.setup();
        renderPerformance();
        await user.click(await screen.findByRole('button', { name: 'Pair filter' }));
        await user.click(screen.getByRole('checkbox', { name: 'BTC/USDT' }));
        await user.click(screen.getByRole('checkbox', { name: 'PAXG/USDT:USDT' }));
        await user.click(screen.getByRole('button', { name: 'Strategy filter' }));
        await user.click(screen.getByRole('checkbox', { name: 'breakout' }));
        await user.click(screen.getByRole('checkbox', { name: 'pullback' }));

        await waitFor(() => {
            expect(mockGetPerformance).toHaveBeenLastCalledWith(
                expect.objectContaining({ id: 'conn-1' }),
                {
                    pairs: ['BTC/USDT', 'PAXG/USDT:USDT'],
                    strategyIds: ['breakout', 'pullback'],
                },
                expect.any(AbortSignal),
            );
        });
        expect(screen.getByText('2 pairs')).toBeInTheDocument();
        expect(screen.getByText('2 strategies')).toBeInTheDocument();

        await user.click(screen.getByRole('button', { name: 'Clear filters' }));
        await waitFor(() => {
            expect(mockGetPerformance).toHaveBeenLastCalledWith(
                expect.objectContaining({ id: 'conn-1' }),
                {},
                expect.any(AbortSignal),
            );
        });
    });

    it('빈 필터 결과를 구분하고 account-wide 상태를 명시한다', async () => {
        const allData = {
            ...basePerformanceData,
            available_pairs: ['BTC/USDT', 'PAXG/USDT:USDT'],
            available_strategies: ['breakout', 'pullback'],
            scope: { pairs: [], strategy_ids: [] },
        } as PerformanceData;
        const emptyData = {
            ...allData,
            trade_count: 0,
            per_pair: [],
            scope: { pairs: ['BTC/USDT'], strategy_ids: [] },
        } as PerformanceData;
        mockGetPerformance.mockImplementation(async (...args: unknown[]) => {
            const filters = args[1] as { pairs?: string[] };
            return filters.pairs?.length ? emptyData : allData;
        });
        const user = userEvent.setup();
        renderPerformance();

        await user.click(await screen.findByRole('button', { name: 'Pair filter' }));
        await user.click(screen.getByRole('checkbox', { name: 'BTC/USDT' }));

        expect(await screen.findByText('No closed trades match this filter.')).toBeInTheDocument();
        expect(screen.queryByText(/No closed trades yet/)).not.toBeInTheDocument();
        expect(screen.getAllByText('Account-wide · unaffected by filters').length).toBeGreaterThan(0);
    });
});

describe('Performance — ATH 카드', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockGetRiskStatus.mockResolvedValue([]);
    });

    it('ath_capital과 ath_drawdown_pct가 없으면 ATH 카드를 표시하지 않는다', async () => {
        // ATH 데이터 미제공 시 카드가 숨겨지는지 확인
        mockGetPerformance.mockResolvedValue(basePerformanceData);
        renderPerformance();
        // 데이터 로드 대기
        await screen.findByText('Total Equity');
        expect(screen.queryByTestId('ath-card')).not.toBeInTheDocument();
    });

    it('ath_drawdown_pct가 0이면 ATH 카드 하락률을 green으로 표시한다', async () => {
        // 하락률 0% 시 green 색상 적용 확인
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            ath_capital: 12000,
            ath_drawdown_pct: 0,
        });
        renderPerformance();
        await screen.findByText('Total Equity');
        const card = screen.getByTestId('ath-card');
        expect(card).toBeInTheDocument();
        const ddEl = card.querySelector('.text-green-400');
        expect(ddEl).toBeInTheDocument();
        expect(ddEl?.textContent).toBe('0.00%');
    });

    it('ath_drawdown_pct가 -3이면 yellow 색상으로 표시한다', async () => {
        // 0~-5% 사이 하락률에서 yellow 강조 확인
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            ath_capital: 12000,
            ath_drawdown_pct: -3,
        });
        renderPerformance();
        await screen.findByText('Total Equity');
        const card = screen.getByTestId('ath-card');
        const ddEl = card.querySelector('.text-yellow-400');
        expect(ddEl).toBeInTheDocument();
        expect(ddEl?.textContent).toBe('-3.00%');
    });

    it('ath_drawdown_pct가 -5 이하이면 red 색상으로 표시한다', async () => {
        // -5% 이하 하락률에서 red 위험 강조 확인
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            ath_capital: 12000,
            ath_drawdown_pct: -8.3,
        });
        renderPerformance();
        await screen.findByText('Total Equity');
        const card = screen.getByTestId('ath-card');
        const ddEl = card.querySelector('.text-red-400');
        expect(ddEl).toBeInTheDocument();
        expect(ddEl?.textContent).toBe('-8.30%');
    });

    it('ath_capital 값이 올바르게 표시된다', async () => {
        // ATH 자산 값이 포맷팅되어 표시되는지 확인
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            ath_capital: 12450.5,
            ath_drawdown_pct: -8.3,
        });
        renderPerformance();
        await screen.findByText('Total Equity');
        const card = screen.getByTestId('ath-card');
        expect(card.textContent).toContain('12,450.50');
    });
});

describe('Performance — 비용 표시', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockGetRiskStatus.mockResolvedValue([]);
    });

    it('commission, funding, total cost를 분리해서 보여준다', async () => {
        // funding credit이 있는 경우 total cost와 funding 값을 별도 표시해야 한다.
        mockGetPerformance.mockResolvedValue(basePerformanceData);
        renderPerformance();

        expect((await screen.findAllByText('Costs')).length).toBeGreaterThan(0);

        expect(screen.getByText('38.00')).toBeInTheDocument();
        expect(screen.getByText('Comm 50.00 / Fund -12.00')).toBeInTheDocument();
        expect(screen.getByText('Costs: 38.00')).toBeInTheDocument();
    });
});

describe('Performance — Lightweight Charts v5', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockGetRiskStatus.mockResolvedValue([]);
    });

    it('누적 PnL과 MDD series를 v5 addSeries API로 생성한다', async () => {
        mockGetPerformance.mockResolvedValue({
            ...basePerformanceData,
            cumulative_pnl: [
                { time: 1_704_067_200, pnl: 100 },
                { time: 1_704_153_600, pnl: 80 },
            ],
            cumulative_pnl_gross: [
                { time: 1_704_067_200, pnl: 110 },
                { time: 1_704_153_600, pnl: 95 },
            ],
        });

        renderPerformance();
        await screen.findByText('Total Equity');

        await waitFor(() => {
            expect(chartMocks.addSeries).toHaveBeenCalledWith('LineSeries', expect.any(Object));
            expect(chartMocks.addSeries).toHaveBeenCalledWith('AreaSeries', expect.any(Object));
        });
    });
});

describe('Performance — Risk Status (Circuit Breaker)', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockGetPerformance.mockResolvedValue(basePerformanceData);
    });

    it('has_reference인 전략의 Circuit Breaker 섹션이 표시된다', async () => {
        // has_reference=true인 RiskStatus 배열 반환 시 섹션이 렌더링되어야 한다
        mockGetRiskStatus.mockResolvedValue([makeRiskStatus({
            strategy_id: 'redacted_24b2dafb1dd03ed4',
            enabled: true,
            state: 'normal',
            scale: 1.0,
            drawdown_pct: -3.45,
            equity: 10000,
            peak: 10360,
            has_reference: true,
            has_simulated: false,
            reference_trade_count: 42,
            missed_trade_count: 0,
            defensive_trade_count: 0,
            missed_trades: [],
        })]);
        renderPerformance();
        await screen.findByText('Circuit Breaker');
        expect(screen.getAllByText('redacted_24b2dafb1dd03ed4')[0]).toBeInTheDocument();
    });

    it('drawdown_pct가 이미 % 단위로 오므로 추가 곱셈 없이 표시된다', async () => {
        // API가 -3.4를 반환하면 화면에 -3.4%로 표시되어야 한다 (이중 곱셈 버그 방지)
        mockGetRiskStatus.mockResolvedValue([makeRiskStatus({
            strategy_id: 'test_strategy',
            enabled: true,
            state: 'normal',
            scale: 1.0,
            drawdown_pct: -3.4,
            equity: 9000,
            peak: 10000,
            has_reference: true,
            has_simulated: false,
            reference_trade_count: 10,
            missed_trade_count: 0,
            defensive_trade_count: 0,
            missed_trades: [],
        })]);
        renderPerformance();
        await screen.findByText('Circuit Breaker');
        expect(screen.getByText('-3.4%')).toBeInTheDocument();
    });

    it('has_reference=false인 항목은 Circuit Breaker 섹션을 표시하지 않는다', async () => {
        // has_reference가 없으면 섹션 자체가 렌더링되지 않아야 한다
        mockGetRiskStatus.mockResolvedValue([makeRiskStatus({
            strategy_id: 'no_ref_strategy',
            enabled: false,
            state: 'normal',
            scale: 1.0,
            drawdown_pct: 0,
            equity: 0,
            peak: 0,
            has_reference: false,
            has_simulated: false,
            reference_trade_count: 0,
            missed_trade_count: 0,
            defensive_trade_count: 0,
            missed_trades: [],
        })]);
        renderPerformance();
        await screen.findByText('Total Equity');
        expect(screen.queryByText('Circuit Breaker')).not.toBeInTheDocument();
    });

    it('전략이 여러 개인 경우 하나의 Circuit Breaker 섹션에 모두 렌더링된다', async () => {
        // 전략 2개 모두 has_reference=true이면 하나의 섹션에 전략명이 2개 표시되어야 한다
        mockGetRiskStatus.mockResolvedValue([
            makeRiskStatus({
                strategy_id: 'strategy_a',
                enabled: true,
                state: 'normal',
                scale: 1.0,
                drawdown_pct: -1.0,
                equity: 10000,
                peak: 10100,
                has_reference: true,
                has_simulated: false,
                reference_trade_count: 20,
                missed_trade_count: 0,
                defensive_trade_count: 0,
                missed_trades: [],
            }),
            makeRiskStatus({
                strategy_id: 'strategy_b',
                enabled: true,
                state: 'defensive',
                scale: 0.5,
                drawdown_pct: -12.0,
                equity: 8800,
                peak: 10000,
                has_reference: true,
                has_simulated: false,
                reference_trade_count: 15,
                missed_trade_count: 2,
                defensive_trade_count: 3,
                missed_trades: [],
            }),
        ]);
        renderPerformance();
        await screen.findByText('Circuit Breaker');
        expect(screen.getAllByText('strategy_a')[0]).toBeInTheDocument();
        expect(screen.getAllByText('strategy_b')[0]).toBeInTheDocument();
    });
});

it('keeps gross PnL visible when historical costs and capital are unavailable', async () => {
    mockGetPerformance.mockResolvedValue({
        ...basePerformanceData, total_fees: null, total_costs: null, net_pnl: null,
        cost_availability: 'unavailable', initial_capital: null, roi_pct: null,
    });
    renderPerformance();
    expect(await screen.findByText('Costs unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Net (- Costs)' })).toBeDisabled();
    expect(screen.getByText('+1000.00')).toBeInTheDocument();
    expect(screen.getAllByText('N/A')).toHaveLength(2);
    expect(screen.getByText('Peak MDD: N/A')).toBeInTheDocument();
});


it('labels a confirmed cost subtotal and its unconfirmed trade scope without inventing net PnL', async () => {
    mockGetPerformance.mockResolvedValue({
        ...basePerformanceData,
        trade_count: 10,
        total_fees: 7,
        total_funding_fee: -2,
        total_costs: 5,
        net_pnl: null,
        cost_availability: 'unavailable',
        unconfirmed_cost_trade_count: 2,
    });
    renderPerformance();
    expect(await screen.findByRole('button', { name: '2 unconfirmed' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Net (- Costs)' })).toBeDisabled();
    expect(screen.getByText('+1000.00')).toBeInTheDocument();
    expect(screen.getByText('5.00')).toBeInTheDocument();
    expect(screen.getByText(/Confirmed · 2\/10 unconfirmed/)).toBeInTheDocument();
    expect(screen.queryByText('+995.00')).not.toBeInTheDocument();
});

it('shows stored provisional costs and net by default while keeping confirmed subtotal distinct', async () => {
    vi.clearAllMocks();
    mockGetRiskStatus.mockResolvedValue([]);
    mockGetPerformance.mockResolvedValue({
        ...basePerformanceData,
        trade_count: 10,
        total_fees: 7, total_funding_fee: -2, total_costs: 5, net_pnl: null,
        provisional_total_fees: 50, provisional_total_funding_fee: -12,
        provisional_total_costs: 38, provisional_net_pnl: 962,
        provisional_cost_source: 'stored_trade_and_confirmed_ledger',
        stored_cost_trade_count: 10,
        cost_availability: 'unavailable', unconfirmed_cost_trade_count: 2,
        cumulative_pnl: [], cumulative_pnl_gross: [{ time: 100, pnl: 1000 }],
        cumulative_pnl_provisional: [{ time: 100, pnl: 962 }],
        per_pair: [{
            ...basePerformanceData, pair: 'BTC/USDT:USDT',
            total_fees: 7, total_funding_fee: -2, total_costs: 5, net_pnl: null,
            provisional_total_fees: 50, provisional_total_funding_fee: -12,
            provisional_total_costs: 38, provisional_net_pnl: 962,
            provisional_cost_source: 'stored_trade_and_confirmed_ledger',
            unconfirmed_cost_trade_count: 2, long_count: 5, short_count: 5,
        }],
        monthly_returns: [{
            period: '2026-09', pnl: 1000, fees: 7, funding_fee: -2,
            total_costs: 5, net_pnl: null,
            provisional_total_fees: 50, provisional_total_funding_fee: -12,
            provisional_total_costs: 38, provisional_net_pnl: 962,
            provisional_cost_source: 'stored_trade_and_confirmed_ledger',
            unconfirmed_cost_trade_count: 2, trade_count: 10, win_rate: 60,
        }],
    });
    renderPerformance();
    const reconciliationToggle = await screen.findByRole('button', { name: '2 unconfirmed' });
    expect(reconciliationToggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByRole('button', { name: 'Net (- Costs)' })).toBeEnabled();
    expect(screen.getAllByText('+962.00')).toHaveLength(3);
    expect(screen.getByText('2026-09')).toBeInTheDocument();
    expect(screen.getByText(/Comm 50.00 \/ Fund -12.00 · Confirmed 5.00/)).toBeInTheDocument();
    await waitFor(() => expect(chartMocks.setData).toHaveBeenCalledWith([{ time: 100, value: 962 }]));
    await userEvent.click(screen.getByRole('button', { name: 'Gross' }));
    expect(screen.getAllByText('+1000.00')).toHaveLength(3);

    // The detail behind the badge is not lost -- expanding it still shows
    // which pair carries the unconfirmed trades.
    await userEvent.click(reconciliationToggle);
    expect(await screen.findByText('Reconciliation Status')).toBeInTheDocument();
    expect(screen.getByText(/BTC\/USDT:USDT:/)).toBeInTheDocument();
    expect(reconciliationToggle).toHaveAttribute('aria-expanded', 'true');
});

it('labels migrated stored costs provisional even when reconciliation is marked available', async () => {
    vi.clearAllMocks();
    mockGetRiskStatus.mockResolvedValue([]);
    mockGetPerformance.mockResolvedValue({
        ...basePerformanceData,
        total_fees: 0.4, total_costs: 0.4, net_pnl: 999.6,
        provisional_total_fees: 9, provisional_total_funding_fee: 0,
        provisional_total_costs: 9, provisional_net_pnl: 991,
        provisional_cost_source: 'stored_trade_and_confirmed_ledger',
        stored_cost_trade_count: 1, unconfirmed_cost_trade_count: 0,
        cost_availability: 'available',
    });
    renderPerformance();
    expect(await screen.findByRole('button', { name: '1 provisional' })).toBeInTheDocument();
    expect(screen.getByText('+991.00')).toBeInTheDocument();
    expect(screen.getByText(/Confirmed 0.40/)).toBeInTheDocument();
});


it('marks partial cost coverage in pair and period rows', async () => {
    mockGetPerformance.mockResolvedValue({
        ...basePerformanceData,
        cost_availability: 'unavailable', net_pnl: null,
        unconfirmed_cost_trade_count: 1,
        per_pair: [{
            ...basePerformanceData, pair: 'BTC/USDT:USDT',
            total_costs: 5, net_pnl: null, unconfirmed_cost_trade_count: 1,
            long_count: 6, short_count: 4,
        }],
        monthly_returns: [{
            period: '2026-09', pnl: 1000, fees: 7, funding_fee: -2,
            total_costs: 5, net_pnl: null, trade_count: 10, win_rate: 60,
            unconfirmed_cost_trade_count: 1,
        }],
    });
    renderPerformance();
    expect(await screen.findByText('BTC/USDT:USDT')).toBeInTheDocument();
    expect(screen.getByText('Confirmed · 1/10 unconfirmed')).toBeInTheDocument();
    expect(screen.getByText('Confirmed costs · 1/10 unconfirmed')).toBeInTheDocument();
});


it('renders reference data without inventing unavailable runtime risk state', async () => {
    mockGetPerformance.mockResolvedValue(basePerformanceData);
    mockGetRiskStatus.mockResolvedValue([makeRiskStatus({
        enabled: null, state: 'unavailable', scale: null, drawdown_pct: null,
        equity: null, peak: null, missed_trades: null, missed_trade_count: null,
        defensive_trade_count: null,
    })]);
    render(<MemoryRouter initialEntries={['/performance/conn-1']}>
        <Routes><Route path="/performance/:connectionId" element={<Performance />} /></Routes>
    </MemoryRouter>);
    expect(await screen.findByText('Reference Backtests')).toBeInTheDocument();
    expect(screen.getByText(/Reference unavailable:/)).toBeInTheDocument();
    expect(screen.queryByText('Normal')).not.toBeInTheDocument();
});


it('links to the Capital page instead of repeating the account return breakdown', async () => {
    mockGetRiskStatus.mockResolvedValue([]);
    mockGetPerformance.mockResolvedValue({...basePerformanceData, initial_capital: null, roi_pct: null,
        account_capital: { basis: null, current_equity: 1045, observed_at: '2026-09-13T00:00:00Z',
            equity_history: [{timestamp:'2026-09-13T00:00:00Z', equity:1045, adjusted_equity:1045, drawdown_pct:1.2}],
            metrics: {from:'2026-09-01T00:00:00Z', to:'2026-09-13T00:00:00Z', profit_on_baseline_pct:4.5, max_drawdown_pct:3.2},
            cashflows: {availability:'available'},
        }});
    render(<MemoryRouter initialEntries={['/performance/conn-1']}>
        <Routes><Route path="/performance/:connectionId" element={<Performance />} /></Routes>
    </MemoryRouter>);
    const link = await screen.findByRole('link', { name: /Account return, drawdown & cash flow/ });
    expect(link).toHaveAttribute('href', '/capital/conn-1');
    expect(screen.getByText(/Account equity 1,045.00/)).toBeInTheDocument();
    expect(screen.getByText('(4.50%)')).toBeInTheDocument();
    expect(screen.queryByText('Account max drawdown')).not.toBeInTheDocument();
});

it('separates historical backtest drawdown from disabled runtime risk', async () => {
    mockGetPerformance.mockResolvedValue(basePerformanceData);
    mockGetRiskStatus.mockResolvedValue([makeRiskStatus({ enabled: false, state: 'disabled',
        drawdown_pct: null, reference_drawdown_pct: -3.25, reference_trade_count: 12,
        availability: { runtime: 'available', reference: 'available' },
    })]);
    render(<MemoryRouter initialEntries={['/performance/conn-1']}><Routes><Route path="/performance/:connectionId" element={<Performance />} /></Routes></MemoryRouter>);
    expect(await screen.findByText('Backtest MDD: -3.25%')).toBeInTheDocument();
    expect(screen.getByText('Trades: 12')).toBeInTheDocument();
});


it('refreshes reference freshness while open and hides metrics when refresh fails', async () => {
    vi.useFakeTimers();
    const accepted = makeRiskStatus({ enabled: false, reference_drawdown_pct: -3.25,
        availability: { runtime: 'available', reference: 'available' } });
    mockGetPerformance.mockResolvedValue(basePerformanceData);
    mockGetRiskStatus.mockResolvedValueOnce([accepted])
        .mockResolvedValueOnce([{ ...accepted, availability: { runtime: 'available', reference: 'stale' }, reference_reason: 'coverage-behind' }])
        .mockRejectedValueOnce(new Error('offline'));
    let view: ReturnType<typeof render> | undefined;
    try {
        await act(async () => { view = renderPerformance(); });
        expect(screen.getByText('Backtest MDD: -3.25%')).toBeInTheDocument();
        await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
        expect(screen.getByText(/Reference stale:/)).toBeInTheDocument();
        expect(screen.queryByText('Backtest MDD: -3.25%')).not.toBeInTheDocument();
        await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
        expect(screen.getByText(/reference-status-fetch-failed/)).toBeInTheDocument();
    } finally {
        view?.unmount();
        vi.useRealTimers();
    }
});
