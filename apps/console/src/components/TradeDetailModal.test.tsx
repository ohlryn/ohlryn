import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi } from 'vitest';
import { TradeDetailModal } from './TradeDetailModal';
import type { TradeHistory } from '../types';

const baseTrade: TradeHistory = {
    trade_id: 1,
    pair: 'BTC/USDT',
    side: 'LONG',
    type: 'futures',
    entry_price: 50000,
    exit_price: 51000,
    amount: 0.1,
    entry_time: '2024-01-01T00:00:00Z',
    exit_time: '2024-01-01T01:00:00Z',
    pnl: 100,
    pnl_pct: 2.0,
    exit_reason: 'take_profit',
    is_open: false,
    leverage: 5,
    fees: 0.5,
    funding_fee: -0.2,
    total_costs: 0.3,
    net_pnl: 99.7,
    slippage: 0.1,
    orders: [],
};

describe('TradeDetailModal', () => {
    it('custom_data가 없으면 Custom Data 섹션을 렌더링하지 않는다', () => {
        // custom_data 없는 거래 시 해당 섹션이 숨겨지는지 확인
        render(<TradeDetailModal trade={baseTrade} onClose={() => {}} />);
        expect(screen.queryByTestId('custom-data-section')).not.toBeInTheDocument();
    });

    it('비용 breakdown을 렌더링한다', () => {
        // commission, funding, total cost, net PnL이 상세 모달에 표시되는지 확인
        render(<TradeDetailModal trade={baseTrade} onClose={() => {}} />);
        expect(screen.getByText('Funding')).toBeInTheDocument();
        expect(screen.getByText('-0.2000')).toBeInTheDocument();
        expect(screen.getByText('Total Cost')).toBeInTheDocument();
        expect(screen.getByText('0.3000')).toBeInTheDocument();
        expect(screen.getByText('Net PnL')).toBeInTheDocument();
        expect(screen.getByText('99.7000')).toBeInTheDocument();
    });

    it('custom_data가 빈 객체면 Custom Data 섹션을 렌더링하지 않는다', () => {
        // custom_data가 빈 객체일 때 섹션이 숨겨지는지 확인
        const trade: TradeHistory = { ...baseTrade, custom_data: {} };
        render(<TradeDetailModal trade={trade} onClose={() => {}} />);
        expect(screen.queryByTestId('custom-data-section')).not.toBeInTheDocument();
    });

    it('custom_data가 있으면 key-value 목록을 렌더링한다', () => {
        // custom_data 키-값 쌍이 올바르게 표시되는지 확인
        const trade: TradeHistory = {
            ...baseTrade,
            custom_data: {
                strategy_state: 'trending',
                score: 42,
            },
        };
        render(<TradeDetailModal trade={trade} onClose={() => {}} />);
        expect(screen.getByTestId('custom-data-section')).toBeInTheDocument();
        expect(screen.getByText('strategy_state')).toBeInTheDocument();
        expect(screen.getByText('trending')).toBeInTheDocument();
        expect(screen.getByText('score')).toBeInTheDocument();
        expect(screen.getByText('42')).toBeInTheDocument();
    });

    it('custom_data value가 object이면 JSON.stringify로 표시한다', () => {
        // 중첩 객체 값이 JSON 문자열로 직렬화되어 표시되는지 확인
        const nested = { a: 1, b: [2, 3] };
        const trade: TradeHistory = {
            ...baseTrade,
            custom_data: { meta: nested },
        };
        render(<TradeDetailModal trade={trade} onClose={() => {}} />);
        expect(screen.getByText(JSON.stringify(nested))).toBeInTheDocument();
    });

    it('risk_pct/risk_scale은 Risk Management 섹션에 포맷팅 표시되고 Custom Data에는 안 보인다', () => {
        // 시스템 키는 별도 섹션에서 의미 있는 라벨로 표시
        const trade: TradeHistory = {
            ...baseTrade,
            custom_data: {
                risk_pct: 0.015,
                risk_scale: 0.5,
                adjust_cnt: 3,
            },
        };
        render(<TradeDetailModal trade={trade} onClose={() => {}} />);
        expect(screen.getByText('Risk Management')).toBeInTheDocument();
        expect(screen.getByText('Initial Risk')).toBeInTheDocument();
        expect(screen.getByText('1.50%')).toBeInTheDocument();
        expect(screen.getByText('Risk Scale')).toBeInTheDocument();
        expect(screen.getByText('50% Defensive')).toBeInTheDocument();
        // Custom Data에는 전략 데이터만
        expect(screen.getByText('adjust_cnt')).toBeInTheDocument();
        expect(screen.queryByText('risk_pct')).not.toBeInTheDocument();
    });

    it('닫기 버튼 클릭 시 onClose가 호출된다', async () => {
        // 모달 닫기 인터랙션 확인
        const onClose = vi.fn();
        render(<TradeDetailModal trade={baseTrade} onClose={onClose} />);
        await userEvent.click(screen.getByRole('button', { name: /close/i }));
        expect(onClose).toHaveBeenCalledOnce();
    });
});

it('shows unavailable order costs without displaying zero or crashing', () => {
    render(<TradeDetailModal trade={{ ...baseTrade, orders: [{
        order_id: 'pending', client_order_id: 'client', pair: 'BTC/USDT', side: 'buy', type: 'limit',
        price: 50000, amount: 0.1, status: 'open', timestamp: '2024-01-01T00:00:00Z',
        position_effect: 'open', tag: null, fees: null, slippage: null,
    }] }} onClose={() => {}} />);
    expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(2);
});

test('서버가 계산한 리스크를 실현 자본 기준과 equity 기준으로 함께 보인다', () => {
    // 진입 시점 계정 기록으로 계산된 값이 custom_data의 옛 비율보다 우선한다.
    render(<TradeDetailModal trade={{
        ...baseTrade,
        risk_pct: 0.0099,
        risk_pct_equity: 0.0121,
        custom_data: { risk_pct: 0.5 },
    }} onClose={() => {}} />);
    expect(screen.getByText('Initial Risk')).toBeInTheDocument();
    expect(screen.getByText('0.99%')).toBeInTheDocument();
    expect(screen.getByText('Equity Risk')).toBeInTheDocument();
    expect(screen.getByText('1.21%')).toBeInTheDocument();
    expect(screen.queryByText('50.00%')).not.toBeInTheDocument();
});

describe('slippage measurement', () => {
    it('legacy zero is unavailable without measurement evidence', () => {
        render(<TradeDetailModal trade={{ ...baseTrade, slippage: 0 }} onClose={() => {}} />);
        const card = screen.getByText('Slippage').parentElement!;
        expect(card).toHaveTextContent('Unavailable');
        expect(card).not.toHaveTextContent('0.0000');
    });

    it('shows measured zero and uses server reference percentage', () => {
        render(<TradeDetailModal trade={{
            ...baseTrade, slippage: 0, slippage_availability: 'available', slippage_pct: 0,
        }} onClose={() => {}} />);
        const card = screen.getByText('Slippage').parentElement!;
        expect(card).toHaveTextContent('0.0000');
        expect(card).toHaveTextContent('(0.0000%)');
    });

    it('does not present a mixed legacy total as complete', () => {
        render(<TradeDetailModal trade={{
            ...baseTrade, slippage: 3, slippage_availability: 'partial', slippage_pct: null,
        }} onClose={() => {}} />);
        expect(screen.getByText('Slippage').parentElement).toHaveTextContent('Partial measurement');
    });

    it('shows order reference and signed favorable percentage', () => {
        render(<TradeDetailModal trade={{
            ...baseTrade, slippage: 20, slippage_availability: 'available', slippage_pct: 1,
            orders: [{
                order_id: 'v', client_order_id: 'c', pair: 'BTC/USDT', side: 'SHORT',
                type: 'LIMIT', price: 101, amount: 2, status: 'FILLED',
                timestamp: baseTrade.entry_time, position_effect: 'open', tag: null,
                fees: 0, slippage: 20, reference_price: 100,
                slippage_availability: 'available', slippage_pct: -1,
            }],
        }} onClose={() => {}} />);
        expect(screen.getByText('Reference 100')).toBeInTheDocument();
        expect(screen.getByText('(-1.0000%)')).toBeInTheDocument();
        expect(screen.getAllByText(/20.0000/)).toHaveLength(2);
    });
});
