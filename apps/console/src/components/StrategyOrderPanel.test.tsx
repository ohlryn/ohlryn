import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { StrategyOrderPanel } from './StrategyOrderPanel';

const position = {
    pair: 'BTC/USDT:USDT', side: 'LONG', amount: 2, entry_price: 100, current_price: 100,
    unrealized_pnl: 0, unrealized_pnl_pct: 0, leverage: 1, entry_time: '2026-06-23T00:00:00Z',
    stop_loss: null, take_profit: null, take_profit_percent: null,
} as const;

const panel = (overrides: Partial<React.ComponentProps<typeof StrategyOrderPanel>> = {}) => (
    <StrategyOrderPanel
        strategyId="trend_btc"
        pair="BTC/USDT:USDT"
        currentPosition={null}
        currentPrice={100}
        leverage={3}
        lastDecision={null}
        strategyBlocked={false}
        operatorBlocked={false}
        onManualEntry={vi.fn().mockResolvedValue(true)}
        onManualAdd={vi.fn().mockResolvedValue(true)}
        onManualReduce={vi.fn().mockResolvedValue(true)}
        onClose={vi.fn().mockResolvedValue(true)}
        onBlock={vi.fn()}
        {...overrides}
    />
);

const confirm = (label: string) => userEvent.click(within(screen.getByRole('dialog', { name: 'Confirm' })).getByRole('button', { name: label }));

describe('StrategyOrderPanel', () => {
    it('진입은 확인을 거친 뒤에만 보내고 성공하면 입력을 비운다', async () => {
        const onManualEntry = vi.fn().mockResolvedValue(true);
        render(panel({ onManualEntry }));
        await userEvent.type(screen.getByPlaceholderText('Stake (strategy default)'), '25');
        await userEvent.click(screen.getByRole('button', { name: 'LONG' }));

        expect(onManualEntry).not.toHaveBeenCalled();
        expect(screen.getByRole('dialog', { name: 'Confirm' })).toHaveTextContent('LONG BTC/USDT:USDT for trend_btc · stake 25 · 3x');
        await confirm('Place order');

        expect(onManualEntry).toHaveBeenCalledWith('long', 25);
        expect(screen.getByPlaceholderText('Stake (strategy default)')).toHaveValue(null);
    });

    it('레버리지는 고르지 못하고 전략의 값으로 잠겨 보인다', () => {
        render(panel());
        expect(screen.queryByPlaceholderText(/Lev/)).toBeNull();
        expect(screen.getByTitle(/cannot choose another/)).toHaveTextContent('3x');
    });

    it('마지막 신호와 반대 방향 진입은 확인에서 경고한다', async () => {
        render(panel({ lastDecision: 'long' }));
        await userEvent.click(screen.getByRole('button', { name: 'SHORT' }));
        expect(screen.getByRole('dialog', { name: 'Confirm' })).toHaveTextContent('opposite of the last signal');

        await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
        await userEvent.click(screen.getByRole('button', { name: 'LONG' }));
        expect(screen.getByRole('dialog', { name: 'Confirm' })).not.toHaveTextContent('opposite');
    });

    it('수동 진입이 실패하면 입력을 유지하고 사유를 보인다', async () => {
        const onManualEntry = vi.fn().mockResolvedValue(false);
        const { rerender } = render(panel({ onManualEntry }));
        await userEvent.type(screen.getByPlaceholderText('Stake (strategy default)'), '25');
        await userEvent.click(screen.getByRole('button', { name: 'SHORT' }));
        await confirm('Place order');

        expect(onManualEntry).toHaveBeenCalledWith('short', 25);
        expect(screen.getByPlaceholderText('Stake (strategy default)')).toHaveValue(25);

        rerender(panel({ onManualEntry, failure: 'insufficient margin' }));
        expect(screen.getByRole('alert')).toHaveTextContent('insufficient margin');
    });

    it('운영자 진입까지 막는 금지 중에는 진입과 추가를 막고 감소·청산은 둔다', () => {
        const { rerender } = render(panel({ operatorBlocked: true }));
        expect(screen.getByRole('button', { name: 'LONG' })).toBeDisabled();
        expect(screen.getByText('An active block also covers operator entries.')).toBeInTheDocument();

        rerender(panel({ operatorBlocked: true, currentPosition: position }));
        expect(screen.getByRole('button', { name: 'Add' })).toBeDisabled();
        expect(screen.getByRole('button', { name: 'Close' })).toBeEnabled();
    });

    it('전략만 막는 금지 중에는 운영자 진입이 열려 있다고 말한다', () => {
        render(panel({ strategyBlocked: true }));
        expect(screen.getByRole('button', { name: 'LONG' })).toBeEnabled();
        expect(screen.getByText(/Your order here is still allowed/)).toBeInTheDocument();
    });

    it('DCA·감축도 확인을 거치고 실패하면 입력을 유지한다', async () => {
        const onManualAdd = vi.fn().mockResolvedValue(false);
        const onManualReduce = vi.fn().mockResolvedValue(false);
        render(panel({ currentPosition: position, onManualAdd, onManualReduce }));

        await userEvent.type(screen.getByPlaceholderText('USDT'), '50');
        await userEvent.click(screen.getByRole('button', { name: 'Add' }));
        await confirm('Add');
        expect(onManualAdd).toHaveBeenCalledWith(50);

        await userEvent.type(screen.getByPlaceholderText('qty'), '2');
        await userEvent.click(screen.getByRole('button', { name: 'Reduce' }));
        expect(screen.getByRole('dialog', { name: 'Confirm' })).toHaveTextContent('(closes it)');
        await confirm('Reduce');
        expect(onManualReduce).toHaveBeenCalledWith(2);

        expect(screen.getByPlaceholderText('USDT')).toHaveValue(50);
        expect(screen.getByPlaceholderText('qty')).toHaveValue(2);
    });

    it('청산은 확인 뒤 보낸다', async () => {
        const onClose = vi.fn().mockResolvedValue(true);
        render(panel({ currentPosition: position, onClose }));
        await userEvent.click(screen.getByRole('button', { name: 'Close' }));
        expect(onClose).not.toHaveBeenCalled();
        await confirm('Close');
        expect(onClose).toHaveBeenCalledOnce();
    });
});
