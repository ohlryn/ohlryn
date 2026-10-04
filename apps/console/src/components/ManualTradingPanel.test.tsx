import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ManualTradingPanel } from './ManualTradingPanel';

const panel = (overrides: Partial<React.ComponentProps<typeof ManualTradingPanel>> = {}) => (
    <ManualTradingPanel
        currentPosition={null}
        currentPrice={100}
        onManualEntry={vi.fn().mockResolvedValue(true)}
        onManualAdd={vi.fn().mockResolvedValue(true)}
        onManualReduce={vi.fn().mockResolvedValue(true)}
        {...overrides}
    />
);

describe('ManualTradingPanel', () => {
    it('수동 진입이 성공하면 입력을 비운다', async () => {
        render(panel());
        await userEvent.type(screen.getByPlaceholderText('Stake (default)'), '25');
        await userEvent.click(screen.getByRole('button', { name: 'LONG' }));

        expect(screen.getByPlaceholderText('Stake (default)')).toHaveValue(null);
    });

    it('수동 진입이 실패하면 입력을 유지하고 사유를 보인다', async () => {
        const onManualEntry = vi.fn().mockResolvedValue(false);
        const { rerender } = render(panel({ onManualEntry }));
        await userEvent.type(screen.getByPlaceholderText('Stake (default)'), '25');
        await userEvent.type(screen.getByPlaceholderText('Lev (default)'), '3');
        await userEvent.click(screen.getByRole('button', { name: 'SHORT' }));

        expect(onManualEntry).toHaveBeenCalledWith('short', 25, 3);
        expect(screen.getByPlaceholderText('Stake (default)')).toHaveValue(25);
        expect(screen.getByPlaceholderText('Lev (default)')).toHaveValue(3);

        rerender(panel({ onManualEntry, failure: 'insufficient margin' }));
        expect(screen.getByRole('alert')).toHaveTextContent('insufficient margin');
    });

    it('DCA·감축도 실패하면 입력을 유지한다', async () => {
        const position = {
            pair: 'BTC/USDT:USDT', side: 'LONG', amount: 2, entry_price: 100, current_price: 100,
            unrealized_pnl: 0, unrealized_pnl_pct: 0, leverage: 1, entry_time: '2026-06-23T00:00:00Z',
            stop_loss: null, take_profit: null, take_profit_percent: null,
        } as const;
        const onManualAdd = vi.fn().mockResolvedValue(false);
        const onManualReduce = vi.fn().mockResolvedValue(false);
        render(panel({ currentPosition: position, onManualAdd, onManualReduce }));

        await userEvent.type(screen.getByPlaceholderText('USDT'), '50');
        await userEvent.click(screen.getByRole('button', { name: 'Add' }));
        await userEvent.type(screen.getByPlaceholderText('qty'), '1');
        await userEvent.click(screen.getByRole('button', { name: 'Reduce' }));

        expect(screen.getByPlaceholderText('USDT')).toHaveValue(50);
        expect(screen.getByPlaceholderText('qty')).toHaveValue(1);
    });
});
