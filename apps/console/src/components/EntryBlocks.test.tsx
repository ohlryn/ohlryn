import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { EntryBlockModal } from './EntryBlocks';

const modal = (onSave = vi.fn()) => {
    render(
        <EntryBlockModal
            strategyId="trend_btc" symbol="BTC/USDT:USDT" strategiesOnSymbol={['trend_btc', 'grid_btc']} botStrategies={5}
            onSave={onSave} onClose={vi.fn()} sending={false} failure={null}
        />,
    );
    return onSave;
};

describe('EntryBlockModal', () => {
    it('기본은 이 전략을 4시간 막고 대상은 전략 이름이다', async () => {
        const onSave = modal();
        await userEvent.click(screen.getByRole('button', { name: 'Block entries' }));
        expect(onSave).toHaveBeenCalledWith({ scope: 'strategy', target: 'trend_btc', duration_seconds: 14_400, cancel_pending: true, include_operator: false });
    });

    it('봇 전체 금지는 대상을 싣지 않고, 해제 전까지와 운영자 포함을 고를 수 있다', async () => {
        const onSave = modal();
        await userEvent.click(screen.getByRole('radio', { name: /Whole bot/ }));
        await userEvent.click(screen.getByRole('button', { name: 'Until lifted' }));
        await userEvent.click(screen.getByRole('checkbox', { name: /Also block my manual entries/ }));
        await userEvent.click(screen.getByRole('button', { name: 'Block entries' }));
        expect(onSave).toHaveBeenCalledWith({ scope: 'bot', cancel_pending: true, include_operator: true });
    });

    it('예약은 시작 시각 없이는 보낼 수 없다', async () => {
        modal();
        await userEvent.click(screen.getByRole('button', { name: 'Schedule' }));
        expect(screen.getByRole('button', { name: 'Block entries' })).toBeDisabled();
    });
});
