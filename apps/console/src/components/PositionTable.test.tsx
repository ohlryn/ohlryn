import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { PositionTable } from './PositionTable';
import type { Position } from '../types';

const basePosition: Position = {
    pair: 'PAXG/USDT:USDT',
    side: 'LONG',
    amount: 0.002,
    entry_price: 4175,
    current_price: 4180,
    unrealized_pnl: 0.01,
    unrealized_pnl_pct: 0.12,
    leverage: 1,
    entry_time: '2026-06-23T00:00:00Z',
    stop_loss: null,
    take_profit: null,
    take_profit_percent: null,
    orders: [],
};

describe('PositionTable', () => {
    it('renders same-pair ensemble positions by strategy and closes the selected strategy row', async () => {
        const onClosePosition = vi.fn();
        const positions: Position[] = [
            { ...basePosition, strategy_id: 'paxg_sma_probe_fast' },
            {
                ...basePosition,
                side: 'SHORT',
                unrealized_pnl: -0.02,
                unrealized_pnl_pct: -0.24,
                strategy_id: 'paxg_sma_probe_slow',
            },
        ];

        render(<PositionTable positions={positions} onClosePosition={onClosePosition} />);

        expect(screen.getByText('paxg_sma_probe_fast')).toBeInTheDocument();
        expect(screen.getByText('paxg_sma_probe_slow')).toBeInTheDocument();

        const slowRow = screen.getByText('paxg_sma_probe_slow').closest('tr');
        expect(slowRow).not.toBeNull();
        const closeButton = within(slowRow as HTMLTableRowElement).getByRole('button', { name: 'Close' });
        await userEvent.click(closeButton);
        await userEvent.click(within(slowRow as HTMLTableRowElement).getByRole('button', { name: 'Confirm?' }));

        expect(onClosePosition).toHaveBeenCalledWith('PAXG/USDT:USDT', 'paxg_sma_probe_slow');
    });

    it('오픈 포지션에 누적 funding fee를 표시한다', () => {
        // reconcile된 funding을 사용자가 포지션 행에서 바로 확인할 수 있어야 한다
        const positions: Position[] = [{ ...basePosition, funding_fee: -0.1234 }];

        render(<PositionTable positions={positions} onClosePosition={vi.fn()} />);

        expect(screen.getByText('Funding')).toBeInTheDocument();
        expect(screen.getByText('-0.1234')).toBeInTheDocument();
    });
});

describe('PositionTable unknown funding', () => {
    it('shows an unestablished funding fee as unavailable rather than zero', () => {
        // funding 원장이 아직 reconcile되지 않은 포지션. 0.0000은 "펀딩을 내지 않았다"는
        // 주장이라 "얼마 냈는지 모른다"와 구분되어야 한다.
        render(<PositionTable positions={[{ ...basePosition, funding_fee: null }]} onClosePosition={vi.fn()} />);
        expect(screen.queryByText('0.0000')).not.toBeInTheDocument();
        expect(screen.getByText('Unavailable')).toBeInTheDocument();
    });
});
