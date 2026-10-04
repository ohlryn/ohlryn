import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { PositionTable } from './PositionTable';
import type { Position } from '../types';
import { commandKey } from '../utils/commands';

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


describe('PositionTable commands', () => {
    const owned = (strategy: string): Position => ({ ...basePosition, strategy_id: strategy });
    const rowOf = (strategy: string) => within(screen.getByText(strategy).closest('tr') as HTMLTableRowElement);

    it('closing 중인 행만 Closing…으로 비활성이 되고 다른 행은 그대로다', () => {
        render(
            <PositionTable
                positions={[owned('fast'), owned('slow')]}
                onClosePosition={vi.fn()}
                commands={{ [commandKey.closePosition('PAXG/USDT:USDT', 'fast')]: { status: 'pending' } }}
            />,
        );

        expect(rowOf('fast').getByRole('button', { name: 'Closing…' })).toBeDisabled();
        expect(rowOf('slow').getByRole('button', { name: 'Close' })).toBeEnabled();
    });

    it('Close All이 진행 중이면 Closing…으로 비활성이다', () => {
        render(
            <PositionTable
                positions={[owned('fast')]}
                onClosePosition={vi.fn()}
                onCloseAll={vi.fn()}
                commands={{ [commandKey.closeAll]: { status: 'pending' } }}
            />,
        );

        expect(screen.getAllByRole('button', { name: 'Closing…' })[0]).toBeDisabled();
        expect(screen.queryByRole('button', { name: 'Close All' })).not.toBeInTheDocument();
    });

    it('실패 사유를 그 행에 보이고 다시 누를 수 있다', async () => {
        const onClosePosition = vi.fn();
        render(
            <PositionTable
                positions={[owned('fast'), owned('slow')]}
                onClosePosition={onClosePosition}
                commands={{ [commandKey.closePosition('PAXG/USDT:USDT', 'fast')]: { status: 'failed', message: 'Position already closed' } }}
            />,
        );

        expect(rowOf('fast').getByRole('alert')).toHaveTextContent('Position already closed');
        expect(rowOf('slow').queryByRole('alert')).not.toBeInTheDocument();
        await userEvent.click(rowOf('fast').getByRole('button', { name: 'Close' }));
        await userEvent.click(rowOf('fast').getByRole('button', { name: 'Confirm?' }));
        expect(onClosePosition).toHaveBeenCalledWith('PAXG/USDT:USDT', 'fast');
    });
});
