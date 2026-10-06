import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi } from 'vitest';
import { PositionDetailModal } from './PositionDetailModal';
import type { Position } from '../types';

const basePosition: Position = {
    pair: 'BTC/USDT',
    side: 'LONG',
    amount: 0.1,
    entry_price: 50000,
    current_price: 51000,
    unrealized_pnl: 100,
    unrealized_pnl_pct: 2.0,
    leverage: 10,
    entry_time: '2024-01-01T00:00:00Z',
    stop_loss: null,
    take_profit: null,
    take_profit_percent: null,
    orders: [],
};

describe('PositionDetailModal', () => {
    it('custom_data가 없으면 Custom Data 섹션을 렌더링하지 않는다', () => {
        // custom_data 없는 포지션 시 해당 섹션이 숨겨지는지 확인
        render(<PositionDetailModal position={basePosition} onClose={() => {}} />);
        expect(screen.queryByText('Custom Data')).not.toBeInTheDocument();
    });

    it('custom_data가 빈 객체면 Custom Data 섹션을 렌더링하지 않는다', () => {
        // custom_data가 빈 객체일 때 섹션이 숨겨지는지 확인
        const pos: Position = { ...basePosition, custom_data: {} };
        render(<PositionDetailModal position={pos} onClose={() => {}} />);
        expect(screen.queryByText('Custom Data')).not.toBeInTheDocument();
    });

    it('risk_pct/risk_scale은 Risk Management 섹션에 포맷팅되어 표시된다', () => {
        // 시스템 키는 Custom Data가 아닌 Risk Management에서 의미 있는 라벨로 표시
        const pos: Position = {
            ...basePosition,
            custom_data: {
                risk_pct: 0.015,
                risk_scale: 0.5,
            },
        };
        render(<PositionDetailModal position={pos} onClose={() => {}} />);
        expect(screen.getByText('Risk Management')).toBeInTheDocument();
        expect(screen.getByText('Initial Risk')).toBeInTheDocument();
        expect(screen.getByText('1.50%')).toBeInTheDocument();
        expect(screen.getByText('Risk Scale')).toBeInTheDocument();
        expect(screen.getByText('50% Defensive')).toBeInTheDocument();
        // Custom Data 섹션에는 표시되지 않음 (시스템 키만 있으므로 섹션 자체가 없음)
        expect(screen.queryByText('Custom Data')).not.toBeInTheDocument();
    });

    it('전략 데이터는 Custom Data 섹션에 표시된다', () => {
        // 시스템 키가 아닌 전략 고유 데이터는 Custom Data에 raw로 표시
        const pos: Position = {
            ...basePosition,
            custom_data: {
                risk_pct: 0.015,
                adjust_cnt: 2,
                half_position: true,
            },
        };
        render(<PositionDetailModal position={pos} onClose={() => {}} />);
        expect(screen.getByText('Custom Data')).toBeInTheDocument();
        expect(screen.getByText('adjust_cnt')).toBeInTheDocument();
        expect(screen.getByText('2')).toBeInTheDocument();
        expect(screen.getByText('half_position')).toBeInTheDocument();
        expect(screen.getByText('true')).toBeInTheDocument();
    });

    it('누적 funding fee를 Funding 카드에 표시한다', () => {
        // 오픈 포지션 상세에서 reconcile된 funding을 확인할 수 있어야 한다
        const pos: Position = { ...basePosition, funding_fee: -2.5 };
        render(<PositionDetailModal position={pos} onClose={() => {}} />);
        expect(screen.getByText('Funding')).toBeInTheDocument();
        expect(screen.getByText('-2.5000')).toBeInTheDocument();
    });

    it('닫기 버튼 클릭 시 onClose가 호출된다', async () => {
        // 모달 닫기 인터랙션 확인
        const onClose = vi.fn();
        render(<PositionDetailModal position={basePosition} onClose={onClose} />);
        await userEvent.click(screen.getByRole('button', { name: /close/i }));
        expect(onClose).toHaveBeenCalledOnce();
    });
});

it('shows unavailable order costs without displaying zero or crashing', () => {
    render(<PositionDetailModal position={{ ...basePosition, orders: [{
        order_id: 'pending', client_order_id: 'client', pair: 'BTC/USDT', side: 'buy', type: 'limit',
        price: 50000, amount: 0.1, status: 'open', timestamp: '2024-01-01T00:00:00Z',
        position_effect: 'open', tag: null, fees: null, slippage: null,
    }] }} onClose={() => {}} />);
    expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(2);
});

test('포지션 상세도 equity 기준 리스크를 보이고, 없으면 그 칸을 비워 둔다', () => {
    const { unmount } = render(<PositionDetailModal position={{
        ...basePosition,
        risk_pct: 0.0099,
        risk_pct_equity: 0.0121,
    }} onClose={() => {}} />);
    expect(screen.getByText('Equity Risk')).toBeInTheDocument();
    expect(screen.getByText('1.21%')).toBeInTheDocument();
    unmount();

    render(<PositionDetailModal position={{ ...basePosition, risk_pct: 0.0099, risk_pct_equity: null }} onClose={() => {}} />);
    expect(screen.getByText('Initial Risk')).toBeInTheDocument();
    expect(screen.queryByText('Equity Risk')).not.toBeInTheDocument();
});

describe('order slippage evidence', () => {
    const order = {
        order_id: 'v', client_order_id: 'c', pair: 'BTC/USDT', side: 'SHORT',
        type: 'LIMIT', price: 101, amount: 2, status: 'FILLED',
        timestamp: basePosition.entry_time, position_effect: 'open', tag: null,
        fees: 0, slippage: 20,
    };

    it('uses the signed percentage and reference from the persisted order', () => {
        render(<PositionDetailModal position={{
            ...basePosition, orders: [{
                ...order, reference_price: 100, slippage_availability: 'available', slippage_pct: -1,
            }],
        }} onClose={() => {}} />);
        expect(screen.getByText('(-1.0000%)')).toBeInTheDocument();
        expect(screen.getByText('Reference 100')).toBeInTheDocument();
    });

    it('does not certify legacy zero', () => {
        render(<PositionDetailModal position={{
            ...basePosition, orders: [{ ...order, slippage: 0 }],
        }} onClose={() => {}} />);
        const cell = screen.getByText('Slippage').closest('table')!.querySelector('tbody tr')!.children[6];
        expect(cell).toHaveTextContent('Unavailable');
        expect(cell).not.toHaveTextContent('0.0000');
    });
});
